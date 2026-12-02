"""Yandex Maps reviews provider using Playwright Chromium and signed fetchReviews API replay."""

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from pydantic import ValidationError
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    BaseReviewProvider,
    CaptchaRequiredError,
    InvalidUrlError,
    ProviderError,
    ProviderParseError,
    ProviderTimeoutError,
    ReviewPage,
)
from reviews_agg.providers.url_resolver import DEFAULT_USER_AGENT, parse_canonical_url
from reviews_agg.schemas.domain import (
    AuthorMeta,
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewFact,
    ReviewPhoto,
    SourceMetadata,
)

logger = logging.getLogger(__name__)

_YANDEX_MAX_PAGE_SIZE = 50
_YANDEX_OFFSET_CAP = 600
_EXTRA_RANKINGS = ("by_rating_asc", "by_rating_desc")
_STATE_VIEW_SCRIPT_RE = re.compile(
    r'<script[^>]*class=["\'][^"\']*\bstate-view\b[^"\']*["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_AVG_BILL_INT_RE = re.compile(r"\d[\d\s\u00a0]*")


class _RetryableYandexError(ProviderError):
    """Internal retryable browser or HTTP error."""


def has_yandex_profile_cookies(profile_dir: Path | str) -> bool:
    """Check whether a Chromium persistent profile contains Yandex cookies."""
    base = Path(profile_dir)
    for candidate in (base / "Default" / "Network" / "Cookies", base / "Default" / "Cookies"):
        if not candidate.is_file():
            continue
        try:
            conn = sqlite3.connect(
                f"file:{candidate.as_posix()}?mode=ro",
                uri=True,
                timeout=0.5,
            )
            try:
                row = conn.execute(
                    "SELECT 1 FROM cookies WHERE host_key LIKE '%yandex.%' LIMIT 1"
                ).fetchone()
                if row is not None:
                    return True
            finally:
                conn.close()
        except sqlite3.Error:
            continue
    return False


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip().replace("\u00a0", "").replace(" ", "")
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _parse_iso_dt(value: Any) -> datetime | None:
    text = _clean_str(value)
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_average_bill_rub(bill_text: str | None) -> int | None:
    if not bill_text:
        return None
    nums: list[int] = []
    for match in _AVG_BILL_INT_RE.findall(bill_text):
        cleaned = match.replace("\u00a0", "").replace(" ", "").strip()
        if cleaned.isdigit():
            nums.append(int(cleaned))
    if not nums:
        return None
    if len(nums) == 1:
        return nums[0]
    return int(round((nums[0] + nums[1]) / 2))


def compute_yandex_signature(params: Mapping[str, str | int]) -> str:
    """Compute Yandex Maps 32-bit unsigned DJB2 XOR signature using JS-compatible %20 encoding."""
    sorted_pairs = sorted((str(k), str(v)) for k, v in params.items() if str(k) != "s")
    encoded = urlencode(sorted_pairs, quote_via=quote)
    h = 5381
    for ch in encoded:
        h = ((h << 5) + h ^ ord(ch)) & 0xFFFFFFFF
    return str(h)


def build_fetch_reviews_url(
    base_url: str,
    base_params: Mapping[str, str],
    *,
    page: int,
    page_size: int = 50,
    ranking: str = "by_time",
) -> str:
    """Build a signed `/maps/api/business/fetchReviews` URL for the target page and ranking."""
    effective_page = max(1, page)
    effective_size = max(1, min(page_size, _YANDEX_MAX_PAGE_SIZE))

    merged: dict[str, str] = {
        str(k): str(v) for k, v in base_params.items() if str(k) != "s"
    }
    merged["page"] = str(effective_page)
    merged["pageSize"] = str(effective_size)
    merged["ranking"] = ranking
    merged["s"] = compute_yandex_signature(merged)

    parsed = urlparse(base_url)
    ordered_params = sorted(merged.items())
    return urlunparse(parsed._replace(query=urlencode(ordered_params, quote_via=quote)))


def _extract_state_view_dict(html_or_json: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(html_or_json, dict):
        return html_or_json
    if not isinstance(html_or_json, str) or not html_or_json.strip():
        raise ProviderParseError("Empty Yandex Maps state-view payload.")

    match = _STATE_VIEW_SCRIPT_RE.search(html_or_json)
    raw_json = match.group(1).strip() if match else html_or_json.strip()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ProviderParseError(f"Malformed Yandex Maps state-view JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ProviderParseError("Expected JSON object in Yandex Maps state-view.")
    return parsed


def parse_yandex_state_view(html_or_json: str | dict[str, Any]) -> NormalizedSummary:
    """Parse card metadata and aspect counters from SSR `<script class='state-view'>`."""
    data = _extract_state_view_dict(html_or_json)
    stack = data.get("stack")
    if not isinstance(stack, list) or not stack or not isinstance(stack[0], dict):
        raise ProviderParseError("Missing stack[0] in Yandex Maps state-view.")
    results = stack[0].get("results")
    if not isinstance(results, dict):
        raise ProviderParseError("Missing stack[0].results in Yandex Maps state-view.")
    items = results.get("items")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ProviderParseError("Missing stack[0].results.items[0] in Yandex Maps state-view.")

    item = items[0]
    external_place_id = _clean_str(str(item.get("id") or ""))
    if not external_place_id:
        raise ProviderParseError("Missing organization id in Yandex Maps state-view item.")

    rating_data = item.get("ratingData") if isinstance(item.get("ratingData"), dict) else {}
    rating: Decimal | None = None
    raw_rating = rating_data.get("ratingValue")
    if isinstance(raw_rating, (int, float)) and not isinstance(raw_rating, bool) and raw_rating > 0:
        try:
            rating = Decimal(str(raw_rating)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ProviderParseError(f"Invalid Yandex rating value: {raw_rating!r}") from exc

    ratings_count = _to_int(rating_data.get("ratingCount"))
    reviews_count = _to_int(rating_data.get("reviewCount"))

    latitude: float | None = None
    longitude: float | None = None
    coords = item.get("coordinates")
    if (
        isinstance(coords, (list, tuple))
        and len(coords) >= 2
        and isinstance(coords[0], (int, float))
        and isinstance(coords[1], (int, float))
        and not isinstance(coords[0], bool)
        and not isinstance(coords[1], bool)
    ):
        # Yandex coordinates are strictly [lon, lat].
        longitude = float(coords[0])
        latitude = float(coords[1])

    parsed_address = _clean_str(item.get("fullAddress")) or _clean_str(item.get("address"))

    facts: list[ReviewFact] = []
    for asp in item.get("aspects") or []:
        if not isinstance(asp, dict):
            continue
        name = _clean_str(asp.get("text"))
        if not name:
            continue
        pos = _to_int(asp.get("positive")) or 0
        neg = _to_int(asp.get("negative")) or 0
        tot = _to_int(asp.get("count"))
        if tot is None:
            tot = pos + neg
        facts.append(
            ReviewFact(
                name=name,
                positive_count=pos,
                negative_count=neg,
                total_count=tot,
            )
        )

    average_check_text: str | None = None
    average_check_rub: int | None = None
    extra: dict[str, Any] = {}

    for feat in item.get("features") or []:
        if not isinstance(feat, dict):
            continue
        feat_id = feat.get("id")
        if feat_id == "average_bill2":
            bill_val = _clean_str(feat.get("value"))
            if bill_val:
                average_check_text = bill_val
                average_check_rub = _parse_average_bill_rub(bill_val)
        elif feat_id == "price_category":
            val = feat.get("value")
            if isinstance(val, list):
                names = [
                    name
                    for entry in val
                    if isinstance(entry, dict) and (name := _clean_str(entry.get("name")))
                ]
                if names:
                    extra["price_category"] = ", ".join(names)

    rubrics = [
        name
        for cat in item.get("categories") or []
        if isinstance(cat, dict) and (name := _clean_str(cat.get("name")))
    ]
    schedule_summary = _clean_str(item.get("workingTimeText"))

    chain = item.get("chain") if isinstance(item.get("chain"), dict) else {}
    external_org_id = _clean_str(str(chain["id"])) if chain.get("id") is not None else None
    org_name = _clean_str(chain.get("name"))
    branch_count = _to_int(chain.get("quantityInCity"))
    chain_seoname = _clean_str(chain.get("seoname"))
    if chain_seoname:
        extra["chain_seoname"] = chain_seoname

    metadata = SourceMetadata(
        external_org_id=external_org_id,
        org_name=org_name,
        branch_count=branch_count,
        average_check_rub=average_check_rub,
        average_check_text=average_check_text,
        rubrics=rubrics,
        schedule_summary=schedule_summary,
        facts=facts,
        extra=extra,
    )

    # Note: item["histogramData"] is hourly visitor traffic, not a 1-5 star rating histogram.
    return NormalizedSummary(
        provider=ProviderType.YANDEX,
        external_place_id=external_place_id,
        rating=rating,
        ratings_count=ratings_count,
        reviews_count=reviews_count,
        parsed_address=parsed_address,
        latitude=latitude,
        longitude=longitude,
        rating_breakdown={},
        metadata=metadata,
    )


def _extract_videos_metadata(raw_videos: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_videos, list):
        return []
    videos: list[dict[str, Any]] = []
    for item in raw_videos:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for key in ("id", "videoId", "url", "videoUrl", "playerUrl", "thumbnailUrl"):
            val = _clean_str(item.get(key))
            if val:
                entry[key] = val
        if tpl := _clean_str(item.get("thumbnailUrlTemplate")):
            entry["thumbnail_url"] = tpl.replace("{size}", "XL")
        if entry:
            videos.append(entry)
    return videos


def parse_yandex_review(raw: dict[str, Any]) -> NormalizedReview:
    """Parse a single Yandex Maps review object into a NormalizedReview DTO."""
    if not isinstance(raw, dict):
        raise ProviderParseError("Expected dict for Yandex Maps review item.")

    review_id = _clean_str(str(raw.get("reviewId") or ""))
    if not review_id:
        raise ProviderParseError("Missing reviewId in Yandex Maps review item.")

    rating = _to_int(raw.get("rating"))
    if rating is None or not (1 <= rating <= 5):
        raise ProviderParseError(
            f"Invalid rating in Yandex Maps review {review_id}: {raw.get('rating')!r}"
        )

    original_text = _clean_str(raw.get("text"))
    text_lang = _clean_str(raw.get("textLanguage"))
    raw_translations = raw.get("textTranslations")
    translations = raw_translations if isinstance(raw_translations, dict) else {}
    ru_translation = _clean_str(translations.get("ru"))

    if text_lang and text_lang.lower() != "ru" and ru_translation:
        text = ru_translation
    else:
        text = original_text

    published_at = _parse_iso_dt(raw.get("updatedTime"))

    author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
    author_name = _clean_str(author.get("name"))
    avatar_tpl = _clean_str(author.get("avatarUrl"))
    author_avatar_url = avatar_tpl.replace("{size}", "islands-200") if avatar_tpl else None

    profession_level = _clean_str(author.get("professionLevel"))
    rtb = _clean_str(author.get("rtb"))
    badges = [rtb] if rtb and rtb != profession_level else []
    author_extra: dict[str, Any] = {}
    if public_id := _clean_str(author.get("publicId")):
        author_extra["public_id"] = public_id
    if rtb_type := _clean_str(author.get("rtbType")):
        author_extra["rtb_type"] = rtb_type

    author_meta = AuthorMeta(
        level=profession_level,
        badges=badges,
        source_platform="yandex",
        extra=author_extra,
    )

    official_reply: OfficialReply | None = None
    biz_comment = raw.get("businessComment")
    if isinstance(biz_comment, dict):
        reply_text = _clean_str(biz_comment.get("text"))
        if reply_text:
            official_reply = OfficialReply(
                text=reply_text,
                replied_at=_parse_iso_dt(biz_comment.get("updatedTime")),
            )

    photos: list[ReviewPhoto] = []
    for photo in raw.get("photos") or []:
        if not isinstance(photo, dict):
            continue
        tpl = _clean_str(photo.get("urlTemplate"))
        if not tpl:
            continue
        photos.append(
            ReviewPhoto(
                url=tpl.replace("{size}", "XL"),
                preview_url=tpl.replace("{size}", "M"),
            )
        )

    reactions_raw = raw.get("reactions") if isinstance(raw.get("reactions"), dict) else {}
    extracted_details: dict[str, Any] = {
        "reactions": {
            "likes": _to_int(reactions_raw.get("likes")) or 0,
            "dislikes": _to_int(reactions_raw.get("dislikes")) or 0,
        },
        "pinned": bool(raw.get("pinned", False)),
        "text_language": text_lang,
        "has_translations": bool(translations),
    }
    if text_lang and text_lang.lower() != "ru" and ru_translation and original_text:
        extracted_details["original_text"] = original_text
    videos = _extract_videos_metadata(raw.get("videos"))
    if videos:
        extracted_details["videos"] = videos

    raw_payload = dict(raw)
    raw_payload["extracted_details"] = extracted_details

    try:
        return NormalizedReview(
            external_review_id=review_id,
            rating=rating,
            text=text,
            published_at=published_at,
            edited_at=None,
            author_name=author_name,
            author_avatar_url=author_avatar_url,
            author_meta=author_meta,
            photos=photos,
            official_reply=official_reply,
            raw_payload=raw_payload,
        )
    except ValidationError as exc:
        raise ProviderParseError(f"Invalid Yandex Maps review payload {review_id}: {exc}") from exc


def extract_rotated_csrf_token(payload: dict[str, Any]) -> str | None:
    """Return a rotated csrfToken when Yandex returns a token refresh instead of review data."""
    if not isinstance(payload, dict):
        return None
    token = _clean_str(payload.get("csrfToken"))
    if not token:
        return None
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("reviews"), list):
        return None
    return token


def filter_yandex_reviews_page(
    page_reviews: list[NormalizedReview],
    *,
    since_dt: datetime | None,
    seen_review_ids: set[str],
    skip_remaining: int = 0,
    max_remaining: int | None = None,
) -> tuple[list[NormalizedReview], bool, bool]:
    """Filter a review page for delta cutoff (ignoring pinned), deduplication, and max cap."""
    effective = page_reviews[skip_remaining:] if skip_remaining else page_reviews
    filtered: list[NormalizedReview] = []
    reached_since_cutoff = False

    for rev in effective:
        is_pinned = bool(rev.raw_payload.get("extracted_details", {}).get("pinned"))
        if (
            since_dt is not None
            and rev.published_at is not None
            and rev.published_at < since_dt
        ):
            if is_pinned:
                continue
            reached_since_cutoff = True
            break
        if rev.external_review_id in seen_review_ids:
            continue
        seen_review_ids.add(rev.external_review_id)
        filtered.append(rev)

    hit_max_reviews = False
    if max_remaining is not None and len(filtered) >= max_remaining:
        filtered = filtered[: max(0, max_remaining)]
        hit_max_reviews = True

    return filtered, reached_since_cutoff, hit_max_reviews


def parse_yandex_reviews_response(
    payload: dict[str, Any],
) -> tuple[list[NormalizedReview], dict[str, Any]]:
    """Parse `/maps/api/business/fetchReviews` JSON response into reviews and pagination params."""
    if not isinstance(payload, dict):
        raise ProviderParseError("Expected JSON object from Yandex fetchReviews.")

    if payload.get("type") == "captcha":
        raise CaptchaRequiredError("Yandex SmartCaptcha required")

    if "error" in payload and payload["error"] is not None:
        return [], {"error": payload["error"]}

    data = payload.get("data")
    if not isinstance(data, dict):
        raise ProviderParseError("Missing 'data' object in Yandex fetchReviews response.")

    raw_reviews = data.get("reviews")
    if not isinstance(raw_reviews, list):
        raise ProviderParseError("Missing 'data.reviews' list in Yandex fetchReviews response.")

    reviews = [parse_yandex_review(item) for item in raw_reviews]
    params = data.get("params") if isinstance(data.get("params"), dict) else {}
    return reviews, dict(params)


def _is_captcha_response(
    *,
    url: str,
    status: int | None,
    html: str = "",
    headers: Mapping[str, str] | None = None,
) -> bool:
    lower_url = url.lower()
    if "showcaptcha" in lower_url:
        return True
    if status == 403:
        return True
    if headers and any(k.lower() == "x-yandex-captcha" for k in headers):
        return True
    return "SmartCaptcha" in html or "CheckboxCaptcha" in html


def _build_reviews_page_url(external_place_id: str, canonical_url: str) -> str:
    clean_id = external_place_id.strip()
    if not clean_id:
        resolved = parse_canonical_url(canonical_url)
        clean_id = resolved.external_place_id
    if not clean_id.isdigit():
        raise InvalidUrlError(f"Invalid Yandex Maps organization ID: {external_place_id!r}")

    parsed = urlparse(canonical_url)
    path = parsed.path or ""
    match = re.search(r"(/org/(?:[^/]+/)?\d+)", path)
    if match:
        return f"https://yandex.ru/maps{match.group(1)}/reviews/"
    return f"https://yandex.ru/maps/org/{clean_id}/reviews/"


def _build_fetch_base_url(page_url: str, fallback_url: str) -> str:
    parsed_page = urlparse(page_url)
    if parsed_page.scheme in {"http", "https"} and parsed_page.netloc:
        return f"{parsed_page.scheme}://{parsed_page.netloc}/maps/api/business/fetchReviews"
    parsed_fb = urlparse(fallback_url)
    return urlunparse(parsed_fb._replace(query="", fragment=""))


class YandexMapsProvider(BaseReviewProvider):
    """Streaming Yandex Maps provider using persistent Chromium and signed fetchReviews replay."""

    provider = ProviderType.YANDEX
    supports_streaming = True

    def __init__(
        self,
        *,
        headless: bool | None = None,
        use_persistent_profile: bool | None = None,
        profile_dir: str | Path | None = None,
        channel: str | None = None,
        timeout_ms: int = 30_000,
        page_size: int = 50,
        request_delay_sec: float = 0.5,
    ) -> None:
        self.headless = settings.PLAYWRIGHT_HEADLESS if headless is None else headless
        self.use_persistent_profile = (
            settings.YANDEX_USE_PERSISTENT_PROFILE
            if use_persistent_profile is None
            else use_persistent_profile
        )
        self.profile_dir = Path(
            profile_dir if profile_dir is not None else settings.YANDEX_PLAYWRIGHT_PROFILE_DIR
        )
        self.channel = settings.YANDEX_PLAYWRIGHT_CHANNEL if channel is None else channel
        self.timeout_ms = timeout_ms
        self.page_size = max(1, min(page_size, _YANDEX_MAX_PAGE_SIZE))
        self.request_delay_sec = request_delay_sec

    async def _fetch_reviews_json(
        self,
        context: Any,
        page: Any,
        url: str,
    ) -> dict[str, Any]:
        """Fetch a signed fetchReviews page with Playwright request API and fetch fallback."""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(2),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=2.0),
            retry=retry_if_exception_type(_RetryableYandexError),
            reraise=True,
        ):
            with attempt:
                try:
                    resp = await context.request.get(
                        url,
                        headers={"Referer": page.url},
                        timeout=self.timeout_ms,
                    )
                    status = resp.status
                    body_text = await resp.text()
                    headers = resp.headers
                except Exception as exc:
                    raise _RetryableYandexError(
                        f"Yandex fetchReviews request failed: {exc}"
                    ) from exc

                if status == 403 or _is_captcha_response(
                    url=resp.url, status=status, html=body_text, headers=headers
                ):
                    raise CaptchaRequiredError("Yandex SmartCaptcha blocked fetchReviews request.")
                if status == 429 or status >= 500:
                    eval_res = await page.evaluate(
                        """async (u) => {
                            const r = await fetch(u, {credentials: 'include'});
                            return {status: r.status, text: await r.text(), url: r.url};
                        }""",
                        url,
                    )
                    eval_status = int(eval_res["status"])
                    eval_text = str(eval_res["text"])
                    if eval_status == 403 or "showcaptcha" in str(eval_res.get("url", "")).lower():
                        raise CaptchaRequiredError(
                            "Yandex SmartCaptcha blocked fetchReviews fallback."
                        )
                    if eval_status == 200:
                        body_text = eval_text
                    else:
                        raise _RetryableYandexError(
                            f"Yandex fetchReviews returned HTTP {eval_status}."
                        )
                elif status != 200:
                    raise ProviderParseError(
                        f"Unexpected HTTP {status} from Yandex fetchReviews."
                    )

                try:
                    parsed = json.loads(body_text)
                except json.JSONDecodeError as exc:
                    raise ProviderParseError(
                        f"Malformed JSON from Yandex fetchReviews: {exc}"
                    ) from exc

                if not isinstance(parsed, dict):
                    raise ProviderParseError("Expected JSON object from Yandex fetchReviews.")
                return parsed

        raise ProviderParseError("Exhausted retries fetching Yandex reviews.")

    async def _fetch_page_with_csrf_retry(
        self,
        context: Any,
        page: Any,
        base_url: str,
        base_params: dict[str, str],
        *,
        page_num: int,
        ranking: str,
    ) -> dict[str, Any]:
        """Fetch a signed page and transparently rotate csrfToken up to 2 times if requested."""
        for attempt_idx in range(3):
            signed_url = build_fetch_reviews_url(
                base_url,
                base_params,
                page=page_num,
                page_size=self.page_size,
                ranking=ranking,
            )
            payload = await self._fetch_reviews_json(context, page, signed_url)
            rotated_token = extract_rotated_csrf_token(payload)
            if rotated_token is None:
                return payload
            base_params["csrfToken"] = rotated_token
            logger.debug(
                "Rotated Yandex csrfToken on page=%d ranking=%s (attempt=%d)",
                page_num,
                ranking,
                attempt_idx + 1,
            )
        raise ProviderParseError(
            f"Yandex fetchReviews kept rotating csrfToken on page={page_num} ranking={ranking}."
        )

    async def iter_pages(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        start_offset: int = 0,
        start_cursor: str | None = None,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
        multi_ranking_on_cap: bool = True,
    ) -> AsyncIterator[ReviewPage]:
        """Yield normalized review pages from Yandex Maps with optional multi-ranking backfill."""
        # Yandex pagination uses deterministic 1-based page numbers via start_offset.
        del start_cursor

        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright

        reviews_url = _build_reviews_page_url(external_place_id, canonical_url)
        effective_since_dt = (
            since_dt.replace(tzinfo=UTC)
            if since_dt is not None and since_dt.tzinfo is None
            else (since_dt.astimezone(UTC) if since_dt is not None else None)
        )

        async with async_playwright() as pw:
            browser: Any = None
            context: Any = None
            if self.use_persistent_profile:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=self.headless,
                    channel=self.channel,
                    user_agent=DEFAULT_USER_AGENT,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 900},
                    args=["--disable-blink-features=AutomationControlled"],
                )
            else:
                browser = await pw.chromium.launch(
                    headless=self.headless,
                    channel=self.channel,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = await browser.new_context(
                    user_agent=DEFAULT_USER_AGENT,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 900},
                )

            try:
                page = context.pages[0] if context.pages else await context.new_page()

                captured_by_time: list[tuple[str, str]] = []
                captured_any: list[tuple[str, str]] = []
                by_time_event = asyncio.Event()
                any_fetch_event = asyncio.Event()

                async def on_response(resp: Any) -> None:
                    if "/maps/api/business/fetchReviews" not in resp.url:
                        return
                    try:
                        body = await resp.text()
                    except Exception:
                        return
                    captured_any.append((resp.url, body))
                    any_fetch_event.set()
                    query_dict = dict(parse_qsl(urlparse(resp.url).query, keep_blank_values=True))
                    if query_dict.get("ranking") == "by_time":
                        captured_by_time.append((resp.url, body))
                        by_time_event.set()

                page.on("response", on_response)

                async for attempt in AsyncRetrying(
                    stop=stop_after_attempt(2),
                    wait=wait_exponential(multiplier=0.5, min=0.5, max=2.0),
                    retry=retry_if_exception_type(_RetryableYandexError),
                    reraise=True,
                ):
                    with attempt:
                        captured_by_time.clear()
                        captured_any.clear()
                        by_time_event.clear()
                        any_fetch_event.clear()
                        try:
                            nav_resp = await page.goto(
                                reviews_url,
                                wait_until="domcontentloaded",
                                timeout=self.timeout_ms,
                            )
                        except PlaywrightTimeoutError as exc:
                            raise _RetryableYandexError(
                                f"Timeout loading Yandex Maps page: {exc}"
                            ) from exc

                        nav_status = nav_resp.status if nav_resp is not None else None
                        nav_headers = nav_resp.headers if nav_resp is not None else {}
                        if nav_status == 429:
                            raise _RetryableYandexError("Yandex Maps returned HTTP 429 limited.")

                        html = await page.content()
                        if _is_captcha_response(
                            url=page.url, status=nav_status, html=html, headers=nav_headers
                        ):
                            raise CaptchaRequiredError(
                                "Yandex SmartCaptcha blocked opening organization card."
                            )

                with contextlib.suppress(PlaywrightTimeoutError):
                    await page.wait_for_selector("script.state-view", timeout=10_000)

                state_locator = page.locator("script.state-view")
                if await state_locator.count() == 0:
                    raise ProviderParseError(
                        f"Missing script.state-view on Yandex Maps page {page.url!r}."
                    )

                state_raw = await state_locator.first.inner_text()
                summary = parse_yandex_state_view(state_raw)
                summary.canonical_url = page.url

                if summary.reviews_count == 0:
                    yield ReviewPage(
                        reviews=[],
                        offset=0,
                        next_offset=0,
                        has_more=False,
                        summary=summary,
                    )
                    return

                # Wait for initial fetchReviews if not already captured during page load.
                if not captured_any:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(any_fetch_event.wait(), timeout=5.0)

                # Best-effort UI click to switch to newest-first (RU or EN); works without it too.
                sort_trigger = page.locator('text="По умолчанию" >> visible=true').or_(
                    page.locator('text="By default" >> visible=true')
                )
                if await sort_trigger.count() > 0:
                    with contextlib.suppress(Exception):
                        by_time_event.clear()
                        await sort_trigger.first.click(timeout=3_000)
                        newest_opt = page.locator('text="По новизне" >> visible=true').or_(
                            page.locator('text="By newest" >> visible=true')
                        )
                        await newest_opt.first.wait_for(state="visible", timeout=3_000)
                        await newest_opt.first.click(timeout=3_000)
                        await asyncio.wait_for(by_time_event.wait(), timeout=6.0)

                if captured_by_time:
                    template_url, first_page_body = captured_by_time[-1]
                    has_by_time_first_body = True
                elif captured_any:
                    template_url, first_page_body = captured_any[-1]
                    has_by_time_first_body = False
                else:
                    raise ProviderParseError(
                        f"Did not capture fetchReviews request on Yandex Maps page {page.url!r}."
                    )

                base_url = _build_fetch_base_url(page.url, template_url)
                base_params = dict(parse_qsl(urlparse(template_url).query, keep_blank_values=True))
                max_pages = _YANDEX_OFFSET_CAP // self.page_size
                start_page = (max(0, start_offset) // self.page_size) + 1

                if start_page > max_pages:
                    summary.metadata.extra["history_capped"] = True
                    summary.metadata.extra["history_cap_limit"] = _YANDEX_OFFSET_CAP
                    yield ReviewPage(
                        reviews=[],
                        offset=start_offset,
                        next_offset=start_offset,
                        has_more=False,
                        summary=summary,
                        source_capped=True,
                        source_cap_reason="yandex_offset_limit_600",
                    )
                    return

                use_multi_ranking = (
                    multi_ranking_on_cap
                    and effective_since_dt is None
                    and start_offset == 0
                    and max_reviews is None
                )

                summary_emitted = False
                total_emitted = 0
                seen_review_ids: set[str] = set()
                skip_remaining = max(0, start_offset) % self.page_size
                hit_by_time_cap = False
                total_count_estimate = summary.reviews_count or 0

                # Phase 1: primary chronological 'by_time' pass.
                for page_num in range(start_page, max_pages + 1):
                    if page_num == 1 and has_by_time_first_body:
                        try:
                            payload = json.loads(first_page_body)
                        except json.JSONDecodeError as exc:
                            raise ProviderParseError(
                                f"Malformed initial fetchReviews JSON: {exc}"
                            ) from exc
                        rotated = extract_rotated_csrf_token(payload)
                        if rotated is not None:
                            base_params["csrfToken"] = rotated
                            payload = await self._fetch_page_with_csrf_retry(
                                context,
                                page,
                                base_url,
                                base_params,
                                page_num=page_num,
                                ranking="by_time",
                            )
                    else:
                        if (page_num > start_page or not has_by_time_first_body) and (
                            self.request_delay_sec > 0
                        ):
                            await asyncio.sleep(self.request_delay_sec)
                        payload = await self._fetch_page_with_csrf_retry(
                            context,
                            page,
                            base_url,
                            base_params,
                            page_num=page_num,
                            ranking="by_time",
                        )

                    page_reviews, params = parse_yandex_reviews_response(payload)
                    page_offset = (page_num - 1) * self.page_size

                    if "error" in params:
                        err = params["error"]
                        err_code = err.get("code") if isinstance(err, dict) else None
                        if err_code == 500 and page_offset >= _YANDEX_OFFSET_CAP:
                            hit_by_time_cap = True
                            break
                        raise ProviderParseError(f"Yandex fetchReviews error: {err}")

                    consumed_before_slice = skip_remaining
                    max_remaining = (
                        max(0, max_reviews - total_emitted)
                        if max_reviews is not None
                        else None
                    )
                    filtered, reached_since_cutoff, hit_max_reviews = filter_yandex_reviews_page(
                        page_reviews,
                        since_dt=effective_since_dt,
                        seen_review_ids=seen_review_ids,
                        skip_remaining=skip_remaining,
                        max_remaining=max_remaining,
                    )
                    skip_remaining = 0

                    total_emitted += len(filtered)
                    next_offset = (
                        page_offset + consumed_before_slice + len(filtered)
                        if hit_max_reviews
                        else page_offset + len(page_reviews)
                    )

                    total_pages = _to_int(params.get("totalPages")) or 0
                    remained = _to_int(params.get("reviewsRemained")) or 0
                    total_count_estimate = _to_int(params.get("count")) or total_count_estimate
                    has_more_server = (
                        bool(page_reviews)
                        and page_num < total_pages
                        and (remained > 0 or next_offset < total_count_estimate)
                    )

                    hit_cap = (
                        not reached_since_cutoff
                        and not hit_max_reviews
                        and has_more_server
                        and (page_num * self.page_size >= _YANDEX_OFFSET_CAP)
                    )

                    if hit_cap and use_multi_ranking:
                        hit_by_time_cap = True
                        yield ReviewPage(
                            reviews=filtered,
                            offset=page_offset,
                            next_offset=next_offset,
                            has_more=True,
                            summary=summary if not summary_emitted else None,
                            reached_since_cutoff=False,
                        )
                        summary_emitted = True
                        break

                    if hit_cap:
                        summary.metadata.extra["history_capped"] = True
                        summary.metadata.extra["history_cap_limit"] = _YANDEX_OFFSET_CAP
                        yield ReviewPage(
                            reviews=filtered,
                            offset=page_offset,
                            next_offset=next_offset,
                            has_more=False,
                            summary=summary,
                            reached_since_cutoff=False,
                            source_capped=True,
                            source_cap_reason="yandex_offset_limit_600",
                        )
                        return

                    has_more = has_more_server and not reached_since_cutoff
                    yield ReviewPage(
                        reviews=filtered,
                        offset=page_offset,
                        next_offset=next_offset,
                        has_more=has_more,
                        summary=summary if not summary_emitted else None,
                        reached_since_cutoff=reached_since_cutoff,
                    )
                    summary_emitted = True

                    if reached_since_cutoff or hit_max_reviews or not has_more:
                        return

                if not hit_by_time_cap:
                    return

                # Phase 2: multi-ranking backfill beyond 600 using by_rating_asc / by_rating_desc.
                for extra_ranking in _EXTRA_RANKINGS:
                    if total_count_estimate > 0 and len(seen_review_ids) >= total_count_estimate:
                        break
                    for page_num in range(1, max_pages + 1):
                        if self.request_delay_sec > 0:
                            await asyncio.sleep(self.request_delay_sec)
                        payload = await self._fetch_page_with_csrf_retry(
                            context,
                            page,
                            base_url,
                            base_params,
                            page_num=page_num,
                            ranking=extra_ranking,
                        )
                        page_reviews, params = parse_yandex_reviews_response(payload)
                        if "error" in params:
                            err = params["error"]
                            err_code = err.get("code") if isinstance(err, dict) else None
                            if err_code == 500:
                                break
                            raise ProviderParseError(f"Yandex fetchReviews error: {err}")

                        if not page_reviews:
                            break

                        unique_batch: list[NormalizedReview] = []
                        for rev in page_reviews:
                            if rev.external_review_id in seen_review_ids:
                                continue
                            seen_review_ids.add(rev.external_review_id)
                            unique_batch.append(rev)

                        total_emitted += len(unique_batch)
                        if unique_batch:
                            yield ReviewPage(
                                reviews=unique_batch,
                                offset=total_emitted - len(unique_batch),
                                next_offset=total_emitted,
                                has_more=True,
                                summary=summary if not summary_emitted else None,
                            )
                            summary_emitted = True

                        total_pages = _to_int(params.get("totalPages")) or 0
                        remained = _to_int(params.get("reviewsRemained")) or 0
                        if (
                            page_num >= total_pages
                            or remained <= 0
                            or (
                                total_count_estimate > 0
                                and len(seen_review_ids) >= total_count_estimate
                            )
                        ):
                            break

                # Close multi-ranking stream and guard against false soft-delete when incomplete.
                is_still_incomplete = (
                    total_count_estimate == 0 or len(seen_review_ids) < total_count_estimate
                )
                if is_still_incomplete:
                    summary.metadata.extra["history_capped"] = True
                    summary.metadata.extra["history_cap_limit"] = len(seen_review_ids)
                yield ReviewPage(
                    reviews=[],
                    offset=total_emitted,
                    next_offset=total_emitted,
                    has_more=False,
                    summary=summary,
                    source_capped=is_still_incomplete,
                    source_cap_reason="yandex_multi_ranking_cap" if is_still_incomplete else None,
                )
            except ProviderError:
                raise
            except PlaywrightTimeoutError as exc:
                raise ProviderTimeoutError(
                    f"Yandex Maps browser operation timed out: {exc}"
                ) from exc
            finally:
                if context is not None:
                    await context.close()
                if browser is not None:
                    await browser.close()

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Fetch card summary and all reviews via `iter_pages`."""
        summary: NormalizedSummary | None = None
        reviews: list[NormalizedReview] = []
        async for page in self.iter_pages(
            external_place_id,
            canonical_url,
            since_dt=since_dt,
            max_reviews=max_reviews,
        ):
            if page.summary is not None:
                summary = page.summary
            reviews.extend(page.reviews)
        if summary is None:
            raise ProviderParseError(
                f"Failed to retrieve summary for Yandex Maps place {external_place_id!r}."
            )
        return ProviderFetchResult(summary=summary, reviews=reviews)
