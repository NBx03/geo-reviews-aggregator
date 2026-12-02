"""Google Maps reviews provider using Playwright, persistent profiles, and RPC replay."""

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import statistics
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from pydantic import ValidationError
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_none

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    BaseReviewProvider,
    CaptchaRequiredError,
    InvalidUrlError,
    ProviderParseError,
    ProviderTimeoutError,
    ReviewPage,
)
from reviews_agg.providers.url_resolver import (
    DEFAULT_USER_AGENT,
    build_google_place_url,
    parse_canonical_url,
)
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

_XSSI_PREFIX_RE = re.compile(r"^\)\]\}'\s*")
_RATING_NUMBER_RE = re.compile(r"(\d+[.,]\d+|\d+)")
_INT_DIGITS_RE = re.compile(r"(\d[\d\s\u00a0]*)")
_BREAKDOWN_STAR_RE = re.compile(r"([1-5])[^,\d]*,\s*([\d\s\u00a0]+)")

_ASPECT_TAGS = frozenset(
    {
        "GUIDED_DINING_FOOD_ASPECT",
        "GUIDED_DINING_SERVICE_ASPECT",
        "GUIDED_DINING_ATMOSPHERE_ASPECT",
    }
)


@dataclass(slots=True)
class _CapturedRpcTemplate:
    url: str
    post_data: str


def strip_xssi_prefix(raw_text: str) -> str:
    """Remove Google's leading `)]}'` anti-XSSI prefix from an RPC response."""
    return _XSSI_PREFIX_RE.sub("", raw_text.lstrip())


def has_saved_auth_session(profile_dir: Path | str) -> bool:
    """Check whether a Chromium persistent profile contains Google auth cookies."""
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
                    "SELECT 1 FROM cookies "
                    "WHERE host_key LIKE '%google.com' "
                    "AND name IN ('SID', 'SAPISID', '__Secure-1PSID', '__Secure-3PSID') "
                    "LIMIT 1"
                ).fetchone()
                if row is not None:
                    return True
            finally:
                conn.close()
        except sqlite3.Error:
            continue
    return False


def _get_nested(data: Any, *path: int | str, default: Any = None) -> Any:
    """Safely traverse nested lists and dicts without raising IndexError/TypeError."""
    current = data
    for key in path:
        if isinstance(key, int):
            if not isinstance(current, list) or key < 0 or key >= len(current):
                return default
            current = current[key]
        elif isinstance(key, str):
            if not isinstance(current, dict) or key not in current:
                return default
            current = current[key]
        else:
            return default
    return current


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
    return None


def _us_to_datetime(value: Any) -> datetime | None:
    microseconds = _to_int(value)
    if microseconds is None or microseconds <= 0:
        return None
    return datetime.fromtimestamp(microseconds / 1_000_000, tz=UTC)


def parse_preview_place_payload(raw_text: str) -> dict[str, Any]:
    """Parse `/maps/preview/place` response into summary metadata and 1..5★ histogram."""
    cleaned = strip_xssi_prefix(raw_text)
    if not cleaned:
        raise ProviderParseError("Empty Google Maps preview/place response.")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ProviderParseError(f"Malformed Google Maps preview/place JSON: {exc}") from exc

    if not isinstance(parsed, list):
        raise ProviderParseError("Expected list at root of Google Maps preview/place response.")

    place = parsed[6] if len(parsed) > 6 and isinstance(parsed[6], list) else None
    if place is None:
        return {}

    name = _clean_str(_get_nested(place, 11))
    raw_rubrics = _get_nested(place, 13)
    rubrics = (
        [item.strip() for item in raw_rubrics if isinstance(item, str) and item.strip()]
        if isinstance(raw_rubrics, list)
        else []
    )
    parsed_address = _clean_str(_get_nested(place, 18))

    rating: Decimal | None = None
    raw_rating = _get_nested(place, 4, 7)
    if isinstance(raw_rating, (int, float)) and not isinstance(raw_rating, bool):
        rating = Decimal(str(raw_rating))

    ratings_count = _to_int(_get_nested(place, 4, 8))

    rating_breakdown: dict[str, int] = {}
    hist = _get_nested(place, 175, 3)
    if isinstance(hist, list) and len(hist) == 5:
        converted = [_to_int(val) for val in hist]
        if all(val is not None for val in converted):
            rating_breakdown = {str(idx + 1): int(converted[idx] or 0) for idx in range(5)}

    return {
        "name": name,
        "rubrics": rubrics,
        "parsed_address": parsed_address,
        "rating": rating,
        "ratings_count": ratings_count,
        "rating_breakdown": rating_breakdown,
    }


def _extract_root_arrays(raw_text: str) -> list[list[Any]]:
    """Parse either a raw listugcposts array or a batchexecute qv9Egd envelope."""
    cleaned = strip_xssi_prefix(raw_text)
    if not cleaned:
        raise ProviderParseError("Empty Google Maps reviews RPC response.")

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        if parsed and isinstance(parsed[0], list) and _get_nested(parsed, 0, 0) == "wrb.fr":
            return _extract_from_batchexecute_chunk(parsed)
        return [parsed]

    roots: list[list[Any]] = []
    for line in cleaned.splitlines():
        candidate = line.strip()
        if not candidate or candidate.isdigit():
            continue
        try:
            chunk = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise ProviderParseError(f"Malformed Google Maps RPC chunk: {exc}") from exc
        if isinstance(chunk, list):
            roots.extend(_extract_from_batchexecute_chunk(chunk))

    if not roots:
        raise ProviderParseError("Could not locate review array in Google Maps RPC response.")
    return roots


def _extract_from_batchexecute_chunk(chunk: list[Any]) -> list[list[Any]]:
    roots: list[list[Any]] = []
    for entry in chunk:
        if (
            isinstance(entry, list)
            and len(entry) >= 3
            and entry[0] == "wrb.fr"
            and entry[1] == "qv9Egd"
            and isinstance(entry[2], str)
        ):
            try:
                inner = json.loads(entry[2])
            except json.JSONDecodeError as exc:
                raise ProviderParseError(f"Malformed qv9Egd inner JSON: {exc}") from exc
            if isinstance(inner, list):
                roots.append(inner)
    return roots


def _extract_guided_dining_details(
    raw: list[Any],
) -> tuple[dict[str, int], str | None, dict[str, str]]:
    """Extract sub-ratings, price per person, and visit details from r[2][6]."""
    sub_ratings: dict[str, int] = {}
    price_per_person: str | None = None
    visit_details: dict[str, str] = {}

    entries = _get_nested(raw, 2, 6)
    if not isinstance(entries, list):
        return sub_ratings, price_per_person, visit_details

    for entry in entries:
        if not isinstance(entry, list):
            continue
        tag = _clean_str(_get_nested(entry, 0, 0))
        label = _clean_str(_get_nested(entry, 5)) or _clean_str(_get_nested(entry, 1))

        if tag in _ASPECT_TAGS:
            score = _to_int(_get_nested(entry, 11, 0))
            if label and score is not None and 1 <= score <= 5:
                sub_ratings[label] = score
            continue

        value = _clean_str(_get_nested(entry, 2, 0, 0, 1))
        if tag == "GUIDED_DINING_PRICE_RANGE":
            if value:
                price_per_person = value
        elif value:
            visit_details[label or tag or "detail"] = value

    return sub_ratings, price_per_person, visit_details


def _extract_language_and_texts(raw: list[Any]) -> dict[str, Any]:
    """Extract original/translated languages and texts from r[2][14] and r[2][15]."""
    lang_block = _get_nested(raw, 2, 14)
    text_block = _get_nested(raw, 2, 15)

    original_language = _clean_str(_get_nested(lang_block, 0))
    translated_language: str | None = None
    is_translated = False
    original_text = _clean_str(_get_nested(text_block, 0, 0))
    translated_text: str | None = None

    has_translated_flag = (
        isinstance(lang_block, list) and len(lang_block) >= 5 and lang_block[4] is True
    )
    second_text = _clean_str(_get_nested(text_block, 1, 0))

    if has_translated_flag or second_text:
        is_translated = True
        translated_language = _clean_str(_get_nested(lang_block, 1))
        translated_text = second_text

    return {
        "original_language": original_language,
        "translated_language": translated_language,
        "is_translated": is_translated,
        "original_text": original_text,
        "translated_text": translated_text,
    }


def _parse_single_review(item: Any) -> NormalizedReview:
    raw = item[0] if isinstance(item, list) and item and isinstance(item[0], list) else item
    if not isinstance(raw, list):
        raise ProviderParseError("Google review item is not a JSON array.")

    external_review_id = _clean_str(_get_nested(raw, 0))
    if not external_review_id:
        raise ProviderParseError("Google review item is missing external_review_id.")

    rating = _to_int(_get_nested(raw, 2, 0, 0))
    if rating is None or not (1 <= rating <= 5):
        raise ProviderParseError(
            f"Invalid rating in Google review {external_review_id}: {rating!r}"
        )

    published_at = _us_to_datetime(_get_nested(raw, 1, 2))
    edited_at = _us_to_datetime(_get_nested(raw, 1, 3))
    if edited_at is not None and published_at is not None and edited_at == published_at:
        edited_at = None

    lang_info = _extract_language_and_texts(raw)
    text = lang_info["translated_text"] or lang_info["original_text"]

    sub_ratings, price_per_person, visit_details = _extract_guided_dining_details(raw)

    author_block = _get_nested(raw, 1, 4, 5)
    author_name = _clean_str(_get_nested(author_block, 0))
    author_avatar_url = _clean_str(_get_nested(author_block, 1))
    author_reviews_count = _to_int(_get_nested(author_block, 5))
    author_photos_count = _to_int(_get_nested(author_block, 6))
    is_local_guide = _get_nested(author_block, 8, 0) is True
    local_guide_level = _to_int(_get_nested(author_block, 8, 1))
    badge_text = _clean_str(_get_nested(author_block, 10, 0))

    if not is_local_guide and badge_text:
        lower_badge = badge_text.lower()
        if "местный эксперт" in lower_badge or "local guide" in lower_badge:
            is_local_guide = True

    badges: list[str] = []
    level: str | None = None
    if is_local_guide:
        badges.append("Local Guide")
        level = f"Local Guide (level {local_guide_level})" if local_guide_level else "Local Guide"

    extra: dict[str, Any] = {}
    author_id = _clean_str(_get_nested(author_block, 3))
    if author_id:
        extra["author_id"] = author_id
    if author_photos_count is not None:
        extra["photos_count"] = author_photos_count
    if badge_text:
        extra["badge_text"] = badge_text

    author_meta = AuthorMeta(
        level=level,
        badges=badges,
        reviews_count=author_reviews_count,
        source_platform="google",
        extra=extra,
    )

    photos: list[ReviewPhoto] = []
    photos_raw = _get_nested(raw, 2, 2)
    if isinstance(photos_raw, list):
        for photo_entry in photos_raw:
            photo_url = _clean_str(_get_nested(photo_entry, 1, 6, 0))
            if photo_url is None:
                candidate = _clean_str(_get_nested(photo_entry, 0))
                if candidate and candidate.startswith("http"):
                    photo_url = candidate
            if photo_url:
                photos.append(ReviewPhoto(url=photo_url, preview_url=photo_url))

    official_reply: OfficialReply | None = None
    reply_block = _get_nested(raw, 3)
    if isinstance(reply_block, list) and reply_block:
        reply_text = _clean_str(_get_nested(reply_block, 14, 0, 0))
        if reply_text is None:
            reply_text = _clean_str(_get_nested(reply_block, 1))
        if reply_text:
            replied_at = _us_to_datetime(_get_nested(reply_block, 2)) or _us_to_datetime(
                _get_nested(reply_block, 1)
            )
            reply_author = _clean_str(_get_nested(reply_block, 0))
            official_reply = OfficialReply(
                text=reply_text,
                replied_at=replied_at,
                author_name=reply_author,
            )

    extracted_details = {
        "sub_ratings": sub_ratings,
        "price_per_person": price_per_person,
        "visit_details": visit_details,
        **lang_info,
    }

    try:
        return NormalizedReview(
            external_review_id=external_review_id,
            rating=rating,
            text=text,
            published_at=published_at,
            edited_at=edited_at,
            author_name=author_name,
            author_avatar_url=author_avatar_url,
            author_meta=author_meta,
            photos=photos,
            official_reply=official_reply,
            raw_payload={"data": raw, "extracted_details": extracted_details},
        )
    except ValidationError as exc:
        raise ProviderParseError(
            f"Failed to validate Google review {external_review_id}: {exc}"
        ) from exc


def parse_listugcposts_payload(raw_text: str) -> tuple[list[NormalizedReview], str | None]:
    """Parse Google Maps listugcposts/qv9Egd RPC response into reviews and next_page_token."""
    roots = _extract_root_arrays(raw_text)
    reviews: list[NormalizedReview] = []
    next_page_token: str | None = None

    for root in roots:
        token = _clean_str(_get_nested(root, 1))
        if token is not None:
            next_page_token = token
        elif len(roots) == 1:
            next_page_token = None

        reviews_raw = _get_nested(root, 2)
        if reviews_raw is None:
            continue
        if not isinstance(reviews_raw, list):
            raise ProviderParseError("Expected list at index 2 of Google reviews RPC payload.")
        for item in reviews_raw:
            reviews.append(_parse_single_review(item))

    return reviews, next_page_token


def _parse_price_per_person(text: str) -> int | None:
    """Convert a Google Guided Dining price range string to integer RUB."""
    normalized = text.replace("\xa0", " ").strip()
    if not normalized:
        return None
    numbers: list[int] = []
    for match in _INT_DIGITS_RE.findall(normalized):
        digits = re.sub(r"\s+", "", match)
        if digits.isdigit():
            numbers.append(int(digits))
    if not numbers:
        return None
    if len(numbers) >= 2:
        return (numbers[0] + numbers[1]) // 2
    return numbers[0]


def _pluralize_reviews_ru(count: int) -> str:
    mod100 = count % 100
    mod10 = count % 10
    if 11 <= mod100 <= 14:
        word = "отзывов"
    elif mod10 == 1:
        word = "отзыв"
    elif 2 <= mod10 <= 4:
        word = "отзыва"
    else:
        word = "отзывов"
    return f"{count} {word}"


def aggregate_review_insights(
    reviews: Sequence[NormalizedReview],
) -> tuple[int | None, str | None, dict[str, float]]:
    """Aggregate median price per person and average sub-ratings across reviews."""
    prices: list[int] = []
    aspect_scores: dict[str, list[int]] = {}

    for rev in reviews:
        details = rev.raw_payload.get("extracted_details")
        if not isinstance(details, dict):
            continue
        price_str = details.get("price_per_person")
        if isinstance(price_str, str):
            parsed_price = _parse_price_per_person(price_str)
            if parsed_price is not None:
                prices.append(parsed_price)
        sub_ratings = details.get("sub_ratings")
        if isinstance(sub_ratings, dict):
            for aspect, score in sub_ratings.items():
                if isinstance(score, int) and not isinstance(score, bool):
                    aspect_scores.setdefault(str(aspect), []).append(score)

    avg_check_rub: int | None = None
    avg_check_text: str | None = None
    if prices:
        avg_check_rub = int(round(float(statistics.median(prices))))
        avg_check_text = f"~{avg_check_rub} ₽ ({_pluralize_reviews_ru(len(prices))})"

    sub_ratings_avg = {
        aspect: round(sum(vals) / len(vals), 2) for aspect, vals in aspect_scores.items() if vals
    }
    return avg_check_rub, avg_check_text, sub_ratings_avg


def build_qv9egd_replay_body(
    template_body: str,
    *,
    page_size: int = 20,
    cursor: str = "",
    sort_code: int = 2,
) -> str | None:
    """Rewrite page_size, cursor, and sort_code in a captured batchexecute qv9Egd form body."""
    if not template_body:
        return None
    pairs = parse_qsl(template_body, keep_blank_values=True)
    if not pairs:
        return None

    freq_index = next((idx for idx, (key, _) in enumerate(pairs) if key == "f.req"), None)
    if freq_index is None:
        return None

    try:
        freq_obj = json.loads(pairs[freq_index][1])
    except json.JSONDecodeError:
        return None

    if not isinstance(freq_obj, list) or not freq_obj or not isinstance(freq_obj[0], list):
        return None

    replaced = False
    for rpc_call in freq_obj[0]:
        if (
            isinstance(rpc_call, list)
            and len(rpc_call) >= 2
            and rpc_call[0] == "qv9Egd"
            and isinstance(rpc_call[1], str)
        ):
            try:
                inner = json.loads(rpc_call[1])
            except json.JSONDecodeError:
                return None
            if not isinstance(inner, list) or len(inner) < 2:
                return None
            inner[1] = [page_size, cursor]
            inner[-1] = [sort_code]
            rpc_call[1] = json.dumps(inner, separators=(",", ":"), ensure_ascii=False)
            replaced = True
            break

    if not replaced:
        return None

    updated_pairs = list(pairs)
    updated_pairs[freq_index] = (
        "f.req",
        json.dumps(freq_obj, separators=(",", ":"), ensure_ascii=False),
    )
    return urlencode(updated_pairs)


def finalize_reviews(
    reviews: list[NormalizedReview],
    *,
    since_dt: datetime | None = None,
    max_reviews: int | None = None,
) -> list[NormalizedReview]:
    """Deduplicate reviews by external_review_id, filter by since_dt, and apply max_reviews."""
    normalized_since = (
        since_dt.replace(tzinfo=UTC)
        if since_dt is not None and since_dt.tzinfo is None
        else since_dt.astimezone(UTC)
        if since_dt is not None
        else None
    )
    deduped: list[NormalizedReview] = []
    seen_ids: set[str] = set()
    for rev in reviews:
        if rev.external_review_id in seen_ids:
            continue
        seen_ids.add(rev.external_review_id)
        if normalized_since is not None:
            effective_dt = rev.edited_at or rev.published_at
            if effective_dt is not None and effective_dt < normalized_since:
                continue
        deduped.append(rev)
        if max_reviews is not None and len(deduped) >= max_reviews:
            break
    return deduped


def is_limited_view_response(
    reviews_count: int,
    next_token: str | None,
    ratings_count: int | None,
    *,
    dom_limited: bool = False,
) -> bool:
    """Return True when Google Maps truncates reviews under Limited View."""
    if dom_limited:
        return True
    if next_token is not None:
        return False
    total_ratings = ratings_count or 0
    return (total_ratings > 5 and reviews_count <= 5) or (
        total_ratings > 20 and reviews_count <= 10
    )


def _parse_rating_and_count(header_text: str | None) -> tuple[Decimal | None, int | None]:
    if not header_text:
        return None, None
    cleaned = header_text.replace("\xa0", " ").strip()
    rating: Decimal | None = None
    ratings_count: int | None = None

    paren_match = re.search(r"\(([\d\s]+)\)", cleaned)
    if paren_match:
        digits = re.sub(r"\s+", "", paren_match.group(1))
        if digits.isdigit():
            ratings_count = int(digits)
        before_paren = cleaned[: paren_match.start()]
    else:
        before_paren = cleaned

    rating_match = _RATING_NUMBER_RE.search(before_paren)
    if rating_match:
        try:
            rating = Decimal(rating_match.group(1).replace(",", "."))
        except InvalidOperation:
            rating = None

    return rating, ratings_count


class GoogleMapsProvider(BaseReviewProvider):
    """Provider fetching place summary and reviews from Google Maps via Playwright."""

    provider = ProviderType.GOOGLE
    supports_streaming = True

    def __init__(
        self,
        *,
        headless: bool | None = None,
        locale: str | None = None,
        timeout_sec: float | None = None,
        scroll_delay_sec: float = 0.8,
        use_persistent_profile: bool | None = None,
        profile_dir: str | Path | None = None,
        channel: str | None = None,
        max_retries: int = 2,
    ) -> None:
        self.headless = settings.PLAYWRIGHT_HEADLESS if headless is None else headless
        self.locale = locale or settings.GOOGLE_MAPS_LOCALE
        self.timeout_sec = (
            timeout_sec if timeout_sec is not None else settings.DEFAULT_REQUEST_TIMEOUT_SEC
        )
        self.scroll_delay_sec = scroll_delay_sec
        self.use_persistent_profile = (
            settings.GOOGLE_USE_PERSISTENT_PROFILE
            if use_persistent_profile is None
            else use_persistent_profile
        )
        raw_profile = (
            profile_dir if profile_dir is not None else settings.GOOGLE_PLAYWRIGHT_PROFILE_DIR
        )
        self.profile_dir = Path(raw_profile)
        self.channel = channel if channel is not None else settings.GOOGLE_PLAYWRIGHT_CHANNEL
        self.max_retries = max(1, max_retries)

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Fetch location summary and reviews by collecting all pages from iter_pages."""
        collected: list[NormalizedReview] = []
        summary: NormalizedSummary | None = None

        async for page in self.iter_pages(
            external_place_id,
            canonical_url,
            start_offset=0,
            since_dt=since_dt,
            max_reviews=max_reviews,
        ):
            if page.summary is not None:
                summary = page.summary
            collected.extend(page.reviews)

        if summary is None:
            summary = NormalizedSummary(
                provider=self.provider,
                external_place_id=external_place_id,
                canonical_url=canonical_url,
            )

        return ProviderFetchResult(summary=summary, reviews=collected)

    async def iter_pages(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        start_offset: int = 0,
        start_cursor: str | None = None,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> AsyncIterator[ReviewPage]:
        """Stream Google Maps review pages with cursor replay and Limited View fallback."""
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright

        normalized_since = (
            since_dt.replace(tzinfo=UTC)
            if since_dt is not None and since_dt.tzinfo is None
            else since_dt.astimezone(UTC)
            if since_dt is not None
            else None
        )
        target_url = build_google_place_url(
            external_place_id,
            canonical_url,
            locale=self.locale,
            gl="ru",
        )
        timeout_ms = int(self.timeout_sec * 1000)
        browser_locale = "ru-RU" if self.locale.lower().startswith("ru") else self.locale

        preview_place_texts: list[str] = []
        captured_rpc_texts: list[str] = []
        captured_templates: list[_CapturedRpcTemplate] = []
        capture_tasks: list[asyncio.Task[None]] = []
        capture_enabled = True
        skip_rpc_capture = False

        async with async_playwright() as pw:
            browser: Any = None
            if self.use_persistent_profile:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=self.headless,
                    channel=self.channel,
                    viewport={"width": 1280, "height": 900},
                    locale=browser_locale,
                    user_agent=DEFAULT_USER_AGENT,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                page = context.pages[0] if context.pages else await context.new_page()
            else:
                browser = await pw.chromium.launch(
                    headless=self.headless,
                    channel=self.channel,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 900},
                    locale=browser_locale,
                    user_agent=DEFAULT_USER_AGENT,
                )
                page = await context.new_page()

            try:

                async def _abort_heavy_assets(route: Any) -> None:
                    if route.request.resource_type in {"image", "media", "font"}:
                        await route.abort()
                    else:
                        await route.continue_()

                await context.route("**/*", _abort_heavy_assets)
                page.set_default_timeout(timeout_ms)

                async def _read_preview(resp: Any) -> None:
                    if not capture_enabled:
                        return
                    with contextlib.suppress(Exception):
                        text = await resp.text()
                        if capture_enabled and text:
                            preview_place_texts.append(text)

                async def _read_reviews_rpc(resp: Any) -> None:
                    if not capture_enabled or skip_rpc_capture:
                        return
                    with contextlib.suppress(Exception):
                        text = await resp.text()
                        if capture_enabled and not skip_rpc_capture and text:
                            captured_rpc_texts.append(text)

                def _on_response(resp: Any) -> None:
                    url = resp.url
                    if "/maps/preview/place" in url:
                        capture_tasks.append(asyncio.create_task(_read_preview(resp)))
                    elif "listugcposts" in url or "rpcids=qv9Egd" in url:
                        if skip_rpc_capture:
                            return
                        req = resp.request
                        if "rpcids=qv9Egd" in url and req.method == "POST" and req.post_data:
                            captured_templates.append(
                                _CapturedRpcTemplate(url=req.url, post_data=req.post_data)
                            )
                        capture_tasks.append(asyncio.create_task(_read_reviews_rpc(resp)))

                page.on("response", _on_response)

                await self._goto_place_with_retry(page, target_url, timeout_ms)

                reviews_tab = page.locator(
                    "button[role='tab']:has-text('Отзывы'), button[role='tab']:has-text('Reviews')"
                ).first
                await reviews_tab.wait_for(state="visible", timeout=timeout_ms)
                self._raise_if_captcha(page.url)

                dom_meta = await self._extract_dom_metadata(page)
                lat, lon = self._extract_coords(page.url, canonical_url)

                await reviews_tab.click()
                await page.wait_for_timeout(1200)

                sort_newest_active = await self._try_sort_newest(
                    page,
                    captured_texts=captured_rpc_texts,
                    capture_tasks=capture_tasks,
                )
                if capture_tasks:
                    await asyncio.gather(*capture_tasks, return_exceptions=True)
                    capture_tasks.clear()

                dom_reviews_info = await self._extract_reviews_tab_dom(page)

                preview_data: dict[str, Any] = {}
                for raw_preview in reversed(preview_place_texts):
                    with contextlib.suppress(ProviderParseError):
                        preview_data = parse_preview_place_payload(raw_preview)
                        if preview_data:
                            break

                rating = preview_data.get("rating") or dom_meta["rating"]
                ratings_count = preview_data.get("ratings_count") or dom_meta["ratings_count"]
                parsed_address = preview_data.get("parsed_address") or dom_meta["parsed_address"]
                rating_breakdown = (
                    preview_data.get("rating_breakdown") or dom_reviews_info["rating_breakdown"]
                )
                rubrics = preview_data.get("rubrics") or dom_meta["rubrics"]
                facts = dom_reviews_info["facts"]

                metadata = SourceMetadata(
                    rubrics=rubrics,
                    schedule_summary=dom_meta["schedule_summary"],
                    facts=facts,
                    extra={
                        "authenticated_profile": False,
                        "rpc_endpoint": "batchexecute:qv9Egd"
                        if captured_templates
                        else "listugcposts",
                    },
                )
                summary = NormalizedSummary(
                    provider=self.provider,
                    external_place_id=external_place_id,
                    canonical_url=canonical_url,
                    rating=rating,
                    ratings_count=ratings_count,
                    reviews_count=None,
                    parsed_address=parsed_address,
                    latitude=lat,
                    longitude=lon,
                    rating_breakdown=rating_breakdown,
                    metadata=metadata,
                )

                template = captured_templates[-1] if captured_templates else None
                seen_ids: set[str] = set()
                all_collected: list[NormalizedReview] = []
                offset = start_offset

                initial_reviews: list[NormalizedReview] = []
                next_token: str | None = None
                for raw_rpc in captured_rpc_texts:
                    batch_reviews, batch_token = parse_listugcposts_payload(raw_rpc)
                    initial_reviews.extend(batch_reviews)
                    next_token = batch_token

                dom_limited = bool(dom_reviews_info["limited_view_detected"])
                is_limited_view = is_limited_view_response(
                    len(initial_reviews),
                    next_token,
                    ratings_count,
                    dom_limited=dom_limited,
                )
                summary.metadata.extra["authenticated_profile"] = (
                    self.use_persistent_profile
                    and has_saved_auth_session(self.profile_dir)
                    and not is_limited_view
                )

                if is_limited_view:
                    # Try one extra replay with sort_code=1 to gather up to ~10 unique reviews.
                    merged_reviews = list(initial_reviews)
                    if template is not None and (
                        max_reviews is None or len(merged_reviews) < max_reviews
                    ):
                        extra_sort_code = 1 if sort_newest_active else 2
                        skip_rpc_capture = True
                        try:
                            extra_text = await self._replay_qv9egd(
                                page,
                                template,
                                page_size=20,
                                cursor="",
                                sort_code=extra_sort_code,
                            )
                        finally:
                            skip_rpc_capture = False
                        if extra_text:
                            with contextlib.suppress(ProviderParseError):
                                extra_reviews, _ = parse_listugcposts_payload(extra_text)
                                merged_reviews.extend(extra_reviews)

                    page_reviews, reached_since, _, _ = self._filter_batch(
                        merged_reviews,
                        seen_ids=seen_ids,
                        since_dt=normalized_since,
                        max_reviews=max_reviews,
                        already_collected=0,
                    )
                    all_collected.extend(page_reviews)
                    avg_rub, avg_text, sub_avgs = aggregate_review_insights(all_collected)
                    if avg_rub is not None:
                        summary.metadata.average_check_rub = avg_rub
                        summary.metadata.average_check_text = avg_text
                    if sub_avgs:
                        summary.metadata.extra["sub_ratings_avg"] = sub_avgs
                    summary.metadata.extra["limited_view"] = True
                    summary.metadata.extra["limited_view_reason"] = (
                        dom_reviews_info["limited_view_reason"]
                        or "Google Maps Limited View (not signed in)"
                    )

                    yield ReviewPage(
                        reviews=page_reviews,
                        offset=offset,
                        next_offset=offset + len(page_reviews),
                        has_more=False,
                        summary=summary,
                        reached_since_cutoff=reached_since,
                        next_cursor=None,
                        limited_view=True,
                    )
                    return

                skip_remaining = 0
                if start_cursor and template is not None:
                    skip_rpc_capture = True
                    try:
                        resumed_text = await self._replay_qv9egd(
                            page,
                            template,
                            page_size=20,
                            cursor=start_cursor,
                            sort_code=2 if sort_newest_active else 1,
                        )
                    finally:
                        skip_rpc_capture = False
                    resumed_ok = False
                    if resumed_text:
                        with contextlib.suppress(ProviderParseError):
                            res_reviews, res_token = parse_listugcposts_payload(resumed_text)
                            if res_reviews or res_token:
                                initial_reviews = res_reviews
                                next_token = res_token
                                resumed_ok = True
                    if not resumed_ok:
                        skip_remaining = max(0, start_offset)
                        logger.warning(
                            "Google Maps start_cursor could not be resumed directly for %s; "
                            "fast-forwarding DOM scroll by %s reviews.",
                            external_place_id,
                            skip_remaining,
                        )
                elif start_offset > 0:
                    skip_remaining = start_offset

                # Full cursor-based pagination (authenticated profile / non-limited session)
                first_page_reviews, reached_since, hit_max, skip_remaining = self._filter_batch(
                    initial_reviews,
                    seen_ids=seen_ids,
                    since_dt=normalized_since,
                    max_reviews=max_reviews,
                    already_collected=0,
                    skip_remaining=skip_remaining,
                )
                all_collected.extend(first_page_reviews)
                avg_rub, avg_text, sub_avgs = aggregate_review_insights(all_collected)
                if avg_rub is not None:
                    summary.metadata.average_check_rub = avg_rub
                    summary.metadata.average_check_text = avg_text
                if sub_avgs:
                    summary.metadata.extra["sub_ratings_avg"] = sub_avgs
                summary.metadata.extra["limited_view"] = False

                has_more = bool(next_token) and not reached_since
                first_next_offset = offset + len(first_page_reviews)
                yield ReviewPage(
                    reviews=first_page_reviews,
                    offset=offset,
                    next_offset=first_next_offset,
                    has_more=has_more,
                    summary=summary,
                    reached_since_cutoff=reached_since,
                    next_cursor=next_token if has_more else None,
                    limited_view=False,
                )
                offset = first_next_offset

                while not hit_max and has_more and next_token is not None:
                    if self.scroll_delay_sec > 0:
                        await asyncio.sleep(self.scroll_delay_sec)

                    raw_batches = await self._scroll_for_next_rpcs(
                        page,
                        captured_texts=captured_rpc_texts,
                        capture_tasks=capture_tasks,
                    )
                    used_replay = False
                    if not raw_batches and template is not None:
                        skip_rpc_capture = True
                        try:
                            replayed = await self._replay_qv9egd(
                                page,
                                template,
                                page_size=20,
                                cursor=next_token,
                                sort_code=2 if sort_newest_active else 1,
                            )
                        finally:
                            skip_rpc_capture = False
                        if replayed:
                            raw_batches = [replayed]
                            used_replay = True

                    if not raw_batches:
                        logger.warning(
                            "Google Maps pagination stalled before EOF for %s (next_token=%s).",
                            external_place_id,
                            next_token,
                        )
                        break

                    batch_reviews: list[NormalizedReview] = []
                    new_token: str | None = None
                    parse_failed = False
                    for raw_next in raw_batches:
                        try:
                            parsed_batch, parsed_token = parse_listugcposts_payload(raw_next)
                        except ProviderParseError:
                            parse_failed = True
                            break
                        batch_reviews.extend(parsed_batch)
                        new_token = parsed_token

                    if parse_failed or not batch_reviews:
                        logger.warning(
                            "Google Maps pagination stopped on %s empty/unparseable batch for %s.",
                            "replay" if used_replay else "DOM scroll",
                            external_place_id,
                        )
                        break

                    page_reviews, reached_since, hit_max, skip_remaining = self._filter_batch(
                        batch_reviews,
                        seen_ids=seen_ids,
                        since_dt=normalized_since,
                        max_reviews=max_reviews,
                        already_collected=len(all_collected),
                        skip_remaining=skip_remaining,
                    )
                    if not page_reviews and skip_remaining == 0 and new_token == next_token:
                        logger.warning(
                            "Google Maps pagination repeated unchanged token for %s; stopping.",
                            external_place_id,
                        )
                        break

                    all_collected.extend(page_reviews)
                    next_token = new_token
                    has_more = bool(next_token) and not reached_since
                    next_offset = offset + len(page_reviews)

                    yield ReviewPage(
                        reviews=page_reviews,
                        offset=offset,
                        next_offset=next_offset,
                        has_more=has_more,
                        summary=None,
                        reached_since_cutoff=reached_since,
                        next_cursor=next_token if has_more else None,
                        limited_view=False,
                    )
                    offset = next_offset

            except PlaywrightTimeoutError as exc:
                raise ProviderTimeoutError(
                    f"Google Maps Playwright operation timed out: {exc}"
                ) from exc
            finally:
                capture_enabled = False
                for task in capture_tasks:
                    task.cancel()
                with contextlib.suppress(Exception):
                    await context.close()
                if browser is not None:
                    with contextlib.suppress(Exception):
                        await browser.close()

    async def _goto_place_with_retry(self, page: Any, target_url: str, timeout_ms: int) -> None:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        retryer = AsyncRetrying(
            stop=stop_after_attempt(self.max_retries),
            wait=wait_none(),
            retry=retry_if_exception_type(ProviderTimeoutError),
            reraise=True,
        )
        async for attempt in retryer:
            with attempt:
                try:
                    await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                    self._raise_if_captcha(page.url)

                    if "consent.google" in page.url:
                        consent_btn = page.locator(
                            "button:has-text('Принять все'), "
                            "button:has-text('Accept all'), "
                            "button:has-text('Отклонить все'), "
                            "button:has-text('Reject all')"
                        ).first
                        if await consent_btn.count():
                            await consent_btn.click()
                            await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                            self._raise_if_captcha(page.url)
                except PlaywrightTimeoutError as exc:
                    raise ProviderTimeoutError(f"Google Maps navigation timed out: {exc}") from exc

    async def _replay_qv9egd(
        self,
        page: Any,
        template: _CapturedRpcTemplate,
        *,
        page_size: int,
        cursor: str,
        sort_code: int,
    ) -> str | None:
        body = build_qv9egd_replay_body(
            template.post_data,
            page_size=page_size,
            cursor=cursor,
            sort_code=sort_code,
        )
        if not body:
            return None
        try:
            return await page.evaluate(
                """async ({url, body}) => {
                    const ct = 'application/x-www-form-urlencoded;charset=UTF-8';
                    const r = await fetch(url, {
                        method: 'POST',
                        credentials: 'include',
                        headers: {'content-type': ct},
                        body,
                    });
                    if (!r.ok) return null;
                    return await r.text();
                }""",
                {"url": template.url, "body": body},
            )
        except Exception:
            return None

    def _filter_batch(
        self,
        reviews: Sequence[NormalizedReview],
        *,
        seen_ids: set[str],
        since_dt: datetime | None,
        max_reviews: int | None,
        already_collected: int,
        skip_remaining: int = 0,
    ) -> tuple[list[NormalizedReview], bool, bool, int]:
        filtered: list[NormalizedReview] = []
        reached_since = False
        hit_max = False
        remaining_to_skip = max(0, skip_remaining)

        for rev in reviews:
            if rev.external_review_id in seen_ids:
                continue
            seen_ids.add(rev.external_review_id)

            if remaining_to_skip > 0:
                remaining_to_skip -= 1
                continue

            effective_dt = rev.edited_at or rev.published_at
            if since_dt is not None and effective_dt is not None and effective_dt < since_dt:
                reached_since = True
                continue

            filtered.append(rev)
            if max_reviews is not None and (already_collected + len(filtered)) >= max_reviews:
                hit_max = True
                break

        return filtered, reached_since, hit_max, remaining_to_skip

    def _raise_if_captcha(self, url: str) -> None:
        if "/sorry/" in url or "sorry/index" in url:
            raise CaptchaRequiredError(f"Google Maps blocked request with CAPTCHA: {url}")

    async def _extract_dom_metadata(self, page: Any) -> dict[str, Any]:
        header_loc = page.locator("div.F7nice").first
        header_text: str | None = None
        if await header_loc.count():
            header_text = await header_loc.inner_text()
        rating, ratings_count = _parse_rating_and_count(header_text)

        if ratings_count is None:
            rating_btn = page.locator("button[jsaction*='pane.rating']").first
            if await rating_btn.count():
                aria = await rating_btn.get_attribute("aria-label")
                if aria:
                    match = _INT_DIGITS_RE.search(aria.replace("\xa0", " "))
                    if match:
                        digits = re.sub(r"\s+", "", match.group(1))
                        if digits.isdigit():
                            ratings_count = int(digits)

        parsed_address: str | None = None
        addr_text_loc = page.locator("button[data-item-id='address'] .Io6YTe").first
        if await addr_text_loc.count():
            parsed_address = _clean_str(await addr_text_loc.inner_text())
        else:
            addr_btn = page.locator("button[data-item-id='address']").first
            if await addr_btn.count():
                aria_addr = await addr_btn.get_attribute("aria-label")
                if aria_addr:
                    parsed_address = _clean_str(re.sub(r"^(?:Адрес|Address):\s*", "", aria_addr))

        dom_extra = await page.evaluate(
            """() => {
                const catBtn = document.querySelector('button[jsaction*="category"]');
                const rubrics = catBtn && catBtn.innerText.trim()
                    ? [catBtn.innerText.trim()]
                    : [];
                const hourSel = 'button[aria-label*="часы работы"], button[aria-label*="hours"]';
                const hourBtns = Array.from(document.querySelectorAll(hourSel))
                    .map(b => b.getAttribute('aria-label') || '')
                    .filter(Boolean);
                let schedule = null;
                if (hourBtns.length > 0) {
                    schedule = hourBtns
                        .map(s => s
                            .replace(/,\\s*Скопировать часы работы$/i, '')
                            .replace(/,\\s*Copy hours$/i, '')
                        )
                        .join('; ');
                }
                return {rubrics, schedule};
            }"""
        )

        return {
            "rating": rating,
            "ratings_count": ratings_count,
            "parsed_address": parsed_address,
            "rubrics": dom_extra.get("rubrics", []),
            "schedule_summary": dom_extra.get("schedule"),
        }

    async def _extract_reviews_tab_dom(self, page: Any) -> dict[str, Any]:
        raw_info = await page.evaluate(
            """() => {
                const bars = Array.from(document.querySelectorAll('tr.BHOKXe[aria-label]'))
                    .map(el => el.getAttribute('aria-label') || '');
                const chips = Array.from(
                    document.querySelectorAll('button.e2moi, div[role="radio"].e2moi')
                ).map(el => (el.innerText || '').trim()).filter(Boolean);

                const bannerEl = document.querySelector('.S3H0Nb');
                const bodyText = document.body.innerText || '';
                const bannerText = bannerEl ? (bannerEl.innerText || '') : '';
                let limitedReason = null;
                if (bannerEl && /ограниченная версия|limited view/i.test(bannerText)) {
                    limitedReason = bannerText.replace(/\\s+/g, ' ').trim();
                } else if (/ограниченная версия google карт|limited view/i.test(bodyText)) {
                    limitedReason = 'Это ограниченная версия Google Карт';
                }
                return {
                    bars,
                    chips,
                    limited_view_detected: Boolean(limitedReason),
                    limited_view_reason: limitedReason,
                };
            }"""
        )

        rating_breakdown: dict[str, int] = {}
        for bar_label in raw_info.get("bars", []):
            normalized = bar_label.replace("\xa0", " ")
            m = _BREAKDOWN_STAR_RE.search(normalized)
            if m:
                digits = re.sub(r"\s+", "", m.group(2))
                if digits.isdigit():
                    rating_breakdown[m.group(1)] = int(digits)

        facts: list[ReviewFact] = []
        for chip_text in raw_info.get("chips", []):
            m = re.match(r"^(.+?)\s+(\d+)$", chip_text.replace("\xa0", " "))
            if m:
                facts.append(ReviewFact(name=m.group(1).strip(), total_count=int(m.group(2))))
            else:
                facts.append(ReviewFact(name=chip_text))

        return {
            "rating_breakdown": rating_breakdown,
            "facts": facts,
            "limited_view_detected": raw_info.get("limited_view_detected", False),
            "limited_view_reason": raw_info.get("limited_view_reason"),
        }

    def _extract_coords(
        self,
        page_url: str,
        canonical_url: str,
    ) -> tuple[float | None, float | None]:
        for candidate in (page_url, canonical_url):
            try:
                resolved = parse_canonical_url(candidate)
            except InvalidUrlError:
                continue
            if resolved.latitude is not None and resolved.longitude is not None:
                return resolved.latitude, resolved.longitude
        return None, None

    async def _try_sort_newest(
        self,
        page: Any,
        *,
        captured_texts: list[str],
        capture_tasks: list[asyncio.Task[None]],
    ) -> bool:
        if not captured_texts:
            await self._wait_for_new_captures(
                page,
                captured_texts=captured_texts,
                capture_tasks=capture_tasks,
                prev_len=0,
                max_wait_ms=4000,
            )

        sort_btn = page.locator(
            "button[aria-haspopup='true']:has-text('Самые релевантные'), "
            "button[aria-haspopup='true']:has-text('Most relevant'), "
            "button[aria-label*='Сортир'], "
            "button[aria-label*='Sort']"
        ).last

        with contextlib.suppress(Exception):
            await sort_btn.wait_for(state="visible", timeout=5000)

        if not await sort_btn.count() or not await sort_btn.is_visible():
            return False

        await sort_btn.click()

        newest_item = page.locator(
            "[role='menuitemradio']:has-text('Сначала новые'), "
            "[role='menuitemradio']:has-text('Новые'), "
            "[role='menuitemradio']:has-text('Newest')"
        ).first
        with contextlib.suppress(Exception):
            await newest_item.wait_for(state="visible", timeout=3000)

        if not await newest_item.count() or not await newest_item.is_visible():
            return False

        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
            capture_tasks.clear()
        captured_texts.clear()

        await newest_item.click()
        await self._wait_for_new_captures(
            page,
            captured_texts=captured_texts,
            capture_tasks=capture_tasks,
            prev_len=0,
            max_wait_ms=5000,
        )
        return True

    async def _wait_for_new_captures(
        self,
        page: Any,
        *,
        captured_texts: list[str],
        capture_tasks: list[asyncio.Task[None]],
        prev_len: int,
        max_wait_ms: int = 3000,
    ) -> list[str]:
        elapsed = 0
        step_ms = 150
        while elapsed <= max_wait_ms:
            if capture_tasks:
                await asyncio.gather(*capture_tasks, return_exceptions=True)
                capture_tasks.clear()
            if len(captured_texts) > prev_len:
                return captured_texts[prev_len:]
            await page.wait_for_timeout(step_ms)
            elapsed += step_ms
        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
            capture_tasks.clear()
        return captured_texts[prev_len:]

    async def _scroll_for_next_rpcs(
        self,
        page: Any,
        *,
        captured_texts: list[str],
        capture_tasks: list[asyncio.Task[None]],
    ) -> list[str]:
        prev_len = len(captured_texts)
        max_wait_ms = max(3000, int(self.scroll_delay_sec * 1000) + 1800)

        for attempt in range(2):
            scrolled = await self._scroll_reviews_container(
                page,
                nudge_up=(attempt > 0),
            )
            batches = await self._wait_for_new_captures(
                page,
                captured_texts=captured_texts,
                capture_tasks=capture_tasks,
                prev_len=prev_len,
                max_wait_ms=max_wait_ms if attempt == 0 else 2500,
            )
            if batches:
                return batches
            if not scrolled and attempt == 0:
                continue
        return []

    async def _scroll_reviews_container(self, page: Any, *, nudge_up: bool = False) -> bool:
        return bool(
            await page.evaluate(
                """(nudgeUp) => {
                    const containers = Array.from(
                        document.querySelectorAll('div.m6QErb.DxyBCb.kA9KIf.dS8AEf')
                    );
                    for (const el of containers) {
                        const hasReview = el.querySelector('[data-review-id]');
                        if (hasReview && el.scrollHeight > el.clientHeight) {
                            if (nudgeUp) {
                                el.scrollTop = Math.max(0, el.scrollTop - 300);
                            }
                            const prev = el.scrollTop;
                            el.scrollTop = el.scrollHeight;
                            el.dispatchEvent(new Event('scroll', { bubbles: true }));
                            return el.scrollTop > prev || nudgeUp;
                        }
                    }
                    return false;
                }""",
                nudge_up,
            )
        )
