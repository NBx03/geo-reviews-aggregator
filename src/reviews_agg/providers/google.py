"""Google Maps reviews provider using Playwright and RPC response interception."""

import asyncio
import contextlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import ValidationError

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    BaseReviewProvider,
    CaptchaRequiredError,
    InvalidUrlError,
    ProviderParseError,
    ProviderTimeoutError,
)
from reviews_agg.providers.url_resolver import DEFAULT_USER_AGENT, parse_canonical_url
from reviews_agg.schemas.domain import (
    AuthorMeta,
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewPhoto,
)

_XSSI_PREFIX_RE = re.compile(r"^\)\]\}'\s*")
_RATING_NUMBER_RE = re.compile(r"(\d+[.,]\d+|\d+)")
_INT_DIGITS_RE = re.compile(r"(\d[\d\s\u00a0]*)")


def strip_xssi_prefix(raw_text: str) -> str:
    """Remove Google's leading `)]}'` anti-XSSI prefix from an RPC response."""
    return _XSSI_PREFIX_RE.sub("", raw_text.lstrip())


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


def _extract_root_arrays(raw_text: str) -> list[list[Any]]:
    """Parse either a raw listugcposts array or a batchexecute qv9Egd envelope."""
    cleaned = strip_xssi_prefix(raw_text)
    if not cleaned:
        raise ProviderParseError("Empty Google Maps reviews RPC response.")

    # Direct listugcposts JSON array
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        if parsed and isinstance(parsed[0], list) and _get_nested(parsed, 0, 0) == "wrb.fr":
            return _extract_from_batchexecute_chunk(parsed)
        return [parsed]

    # Length-prefixed batchexecute chunks: <len>\n<json_array>\n...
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


def _parse_single_review(item: Any) -> NormalizedReview:
    # Each entry in root[2] is typically a 1-element list wrapping the review array.
    raw = (
        item[0]
        if isinstance(item, list) and item and isinstance(item[0], list)
        else item
    )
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

    text = _clean_str(_get_nested(raw, 2, 15, 0, 0))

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
            raw_payload={"data": raw},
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


def _with_hl_param(url: str, locale: str) -> str:
    parsed = urlparse(url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "hl"]
    params.append(("hl", locale))
    return urlunparse(parsed._replace(query=urlencode(params)))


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

    def __init__(
        self,
        *,
        headless: bool | None = None,
        locale: str | None = None,
        timeout_sec: float | None = None,
        scroll_delay_sec: float = 0.8,
    ) -> None:
        self.headless = settings.PLAYWRIGHT_HEADLESS if headless is None else headless
        self.locale = locale or settings.GOOGLE_MAPS_LOCALE
        self.timeout_sec = (
            timeout_sec if timeout_sec is not None else settings.DEFAULT_REQUEST_TIMEOUT_SEC
        )
        self.scroll_delay_sec = scroll_delay_sec

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Open Google Maps place card in Chromium, intercept reviews RPCs, and normalize."""
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright

        normalized_since = (
            since_dt.replace(tzinfo=UTC)
            if since_dt is not None and since_dt.tzinfo is None
            else since_dt.astimezone(UTC)
            if since_dt is not None
            else None
        )
        target_url = _with_hl_param(canonical_url, self.locale)
        timeout_ms = int(self.timeout_sec * 1000)
        browser_locale = "ru-RU" if self.locale.lower().startswith("ru") else self.locale

        captured_texts: list[str] = []
        capture_tasks: list[asyncio.Task[None]] = []
        capture_enabled = True

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 900},
                locale=browser_locale,
                user_agent=DEFAULT_USER_AGENT,
            )
            try:
                async def _abort_heavy_assets(route: Any) -> None:
                    if route.request.resource_type in {"image", "media", "font"}:
                        await route.abort()
                    else:
                        await route.continue_()

                await context.route("**/*", _abort_heavy_assets)
                page = await context.new_page()
                page.set_default_timeout(timeout_ms)

                async def _read_response(resp: Any) -> None:
                    if not capture_enabled:
                        return
                    with contextlib.suppress(Exception):
                        text = await resp.text()
                        if capture_enabled and text:
                            captured_texts.append(text)

                def _on_response(resp: Any) -> None:
                    url = resp.url
                    if "listugcposts" in url or "rpcids=qv9Egd" in url:
                        capture_tasks.append(asyncio.create_task(_read_response(resp)))

                page.on("response", _on_response)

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

                reviews_tab = page.locator(
                    "button[role='tab']:has-text('Отзывы'), "
                    "button[role='tab']:has-text('Reviews')"
                ).first
                await reviews_tab.wait_for(state="visible", timeout=timeout_ms)
                self._raise_if_captcha(page.url)

                rating, ratings_count, parsed_address = await self._extract_dom_summary(page)
                lat, lon = self._extract_coords(page.url, canonical_url)

                await reviews_tab.click()
                await page.wait_for_timeout(1200)

                sort_newest_active = await self._try_sort_newest(
                    page,
                    captured_texts=captured_texts,
                    capture_tasks=capture_tasks,
                )

                collected: list[NormalizedReview] = []
                seen_ids: set[str] = set()
                processed_batches = 0
                last_next_token: str | None = None
                stop_scrolling = False
                stale_scrolls = 0

                async def _drain_captured() -> int:
                    nonlocal processed_batches, last_next_token, stop_scrolling
                    if capture_tasks:
                        await asyncio.gather(*capture_tasks, return_exceptions=True)
                        capture_tasks.clear()

                    added = 0
                    while processed_batches < len(captured_texts):
                        raw_payload = captured_texts[processed_batches]
                        processed_batches += 1
                        batch_reviews, token = parse_listugcposts_payload(raw_payload)
                        last_next_token = token

                        for rev in batch_reviews:
                            if rev.external_review_id in seen_ids:
                                continue
                            seen_ids.add(rev.external_review_id)

                            effective_dt = rev.edited_at or rev.published_at
                            if (
                                sort_newest_active
                                and normalized_since is not None
                                and effective_dt is not None
                                and effective_dt < normalized_since
                            ):
                                stop_scrolling = True
                                continue

                            collected.append(rev)
                            added += 1

                            if max_reviews is not None and len(collected) >= max_reviews:
                                stop_scrolling = True
                                break

                    if processed_batches > 0 and last_next_token is None:
                        stop_scrolling = True
                    return added

                await _drain_captured()

                while not stop_scrolling and stale_scrolls < 4:
                    scrolled = await self._scroll_reviews_container(page)
                    await page.wait_for_timeout(int(self.scroll_delay_sec * 1000))
                    newly_added = await _drain_captured()
                    if newly_added == 0 or not scrolled:
                        stale_scrolls += 1
                    else:
                        stale_scrolls = 0

                collected = finalize_reviews(
                    collected,
                    since_dt=normalized_since,
                    max_reviews=max_reviews,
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
                )
                return ProviderFetchResult(summary=summary, reviews=collected)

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
                with contextlib.suppress(Exception):
                    await browser.close()

    def _raise_if_captcha(self, url: str) -> None:
        if "/sorry/" in url or "sorry/index" in url:
            raise CaptchaRequiredError(f"Google Maps blocked request with CAPTCHA: {url}")

    async def _extract_dom_summary(
        self,
        page: Any,
    ) -> tuple[Decimal | None, int | None, str | None]:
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
                    parsed_address = _clean_str(
                        re.sub(r"^(?:Адрес|Address):\s*", "", aria_addr)
                    )

        return rating, ratings_count, parsed_address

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
        sort_btn = page.locator(
            "button[aria-haspopup='true']:has-text('Самые релевантные'), "
            "button[aria-haspopup='true']:has-text('Most relevant'), "
            "button[aria-label*='Сортир'], "
            "button[aria-label*='Sort']"
        ).last

        if not await sort_btn.count() or not await sort_btn.is_visible():
            return False

        await sort_btn.click()
        await page.wait_for_timeout(500)

        newest_item = page.locator(
            "[role='menuitemradio']:has-text('Сначала новые'), "
            "[role='menuitemradio']:has-text('Новые'), "
            "[role='menuitemradio']:has-text('Newest')"
        ).first
        if not await newest_item.count() or not await newest_item.is_visible():
            return False

        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
            capture_tasks.clear()
        captured_texts.clear()

        await newest_item.click()
        await page.wait_for_timeout(1500)
        return True

    async def _scroll_reviews_container(self, page: Any) -> bool:
        return bool(
            await page.evaluate(
                """() => {
                    const containers = Array.from(
                        document.querySelectorAll('div.m6QErb.DxyBCb.kA9KIf.dS8AEf')
                    );
                    for (const el of containers) {
                        const hasReview = el.querySelector('[data-review-id]');
                        if (hasReview && el.scrollHeight > el.clientHeight) {
                            const prev = el.scrollTop;
                            el.scrollTop = el.scrollHeight;
                            return el.scrollTop > prev;
                        }
                    }
                    return false;
                }"""
            )
        )
