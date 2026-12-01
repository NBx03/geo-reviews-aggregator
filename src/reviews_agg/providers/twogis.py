"""2GIS reviews provider using public 2GIS reviews, ratings, facts, and catalog APIs."""

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import ValidationError
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_none,
)

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    BaseReviewProvider,
    InvalidUrlError,
    ProviderError,
    ProviderParseError,
    ProviderTimeoutError,
    RateLimitError,
    ReviewPage,
)
from reviews_agg.providers.url_resolver import DEFAULT_USER_AGENT, parse_canonical_url
from reviews_agg.schemas.domain import (
    AuthorMeta,
    BranchCandidate,
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewFact,
    ReviewPhoto,
    SourceMetadata,
)

logger = logging.getLogger(__name__)

DEFAULT_TWOGIS_PUBLIC_KEY = "6e7e1929-4ea9-4a5d-8c05-d601860389bd"
_REVIEWS_FIELDS = (
    "meta.providers,meta.branch_rating,meta.branch_reviews_count,"
    "meta.total_count,reviews.hiding_reason,reviews.emojis,reviews.trust_factors"
)
_CATALOG_BYID_FIELDS = (
    "items.point,items.address_name,items.full_address_name,items.region_id,"
    "items.org,items.rubrics,items.schedule,items.attribute_groups,items.reviews"
)
_CATALOG_BRANCHES_FIELDS = (
    "items.point,items.address_name,items.full_address_name,items.reviews,items.org,items.schedule"
)
_DEFAULT_PAGE_LIMIT = 50
_AVG_CHECK_NUM_RE = re.compile(r"\d[\d\s\u00a0]*")
_RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})


class _RetryableHttpError(ProviderError):
    """Internal retryable HTTP/transport error."""


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _pick_preview_url(
    preview_urls: Any,
    preferred_keys: tuple[str, ...],
) -> str | None:
    if not isinstance(preview_urls, dict):
        return None
    for key in preferred_keys:
        val = preview_urls.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for val in preview_urls.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_badges(trust_factors: Any) -> list[str]:
    if not trust_factors:
        return []
    badges: list[str] = []
    if isinstance(trust_factors, list):
        for item in trust_factors:
            if isinstance(item, str) and item.strip():
                badges.append(item.strip())
            elif isinstance(item, dict):
                label = item.get("title") or item.get("name") or item.get("code")
                if isinstance(label, str) and label.strip():
                    badges.append(label.strip())
    elif isinstance(trust_factors, dict):
        for key, val in trust_factors.items():
            if val:
                badges.append(str(key))
    return badges


def _parse_rating_breakdown(payload: dict[str, Any] | None) -> tuple[dict[str, int], int | None]:
    """Parse star distribution (1..5) and total ratings count from /2.0/objects/{id}/ratings."""
    if not isinstance(payload, dict):
        return {}, None
    ratings = payload.get("ratings")
    if not isinstance(ratings, dict) or not ratings:
        return {}, None

    breakdown: dict[str, int] = {}
    for star in ("1", "2", "3", "4", "5"):
        if star in ratings and ratings[star] is not None:
            try:
                breakdown[star] = int(ratings[star])
            except (TypeError, ValueError) as exc:
                raise ProviderParseError(
                    "Invalid ratings breakdown in 2GIS ratings response."
                ) from exc

    if not breakdown:
        return {}, None
    return breakdown, sum(breakdown.values())


def _parse_facts(payload: dict[str, Any] | None) -> list[ReviewFact]:
    """Parse review topic facts from /2.0/objects/branch/{id}/facts."""
    if not isinstance(payload, dict):
        return []
    raw_facts = payload.get("facts")
    if not isinstance(raw_facts, list):
        return []

    facts: list[ReviewFact] = []
    for item in raw_facts:
        if isinstance(item, str) and item.strip():
            facts.append(ReviewFact(name=item.strip()))
            continue
        if not isinstance(item, dict):
            continue
        raw_name = item.get("value") or item.get("name") or item.get("title")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        pos = int(item.get("positive_count") or 0)
        neg = int(item.get("negative_count") or 0)
        total = int(item.get("total_count") or item.get("count") or (pos + neg))
        sentiment = item.get("sentiment") if isinstance(item.get("sentiment"), str) else None
        facts.append(
            ReviewFact(
                name=raw_name.strip(),
                positive_count=pos,
                negative_count=neg,
                total_count=total,
                sentiment=sentiment,
            )
        )
    return facts


def _parse_emojis(
    payload: dict[str, Any] | None = None,
    reviews_raw: Sequence[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Aggregate emoji reaction counts from an endpoint payload or review items."""
    counts: dict[str, int] = {}

    def _add_emoji_list(items: Any) -> None:
        if not isinstance(items, list):
            return
        for entry in items:
            if not isinstance(entry, dict):
                continue
            emoji_id = entry.get("id") or entry.get("name") or entry.get("emoji")
            if not isinstance(emoji_id, str) or not emoji_id.strip():
                continue
            key = emoji_id.strip()
            count = int(entry.get("count") or 1)
            counts[key] = counts.get(key, 0) + count

    if isinstance(payload, dict):
        emojis_val = payload.get("emojis")
        if isinstance(emojis_val, dict):
            for k, v in emojis_val.items():
                if v is not None:
                    counts[str(k)] = counts.get(str(k), 0) + int(v)
        elif isinstance(emojis_val, list):
            _add_emoji_list(emojis_val)

    if reviews_raw:
        for rev in reviews_raw:
            if isinstance(rev, dict):
                _add_emoji_list(rev.get("emojis"))

    return counts


def _extract_average_check(text: str) -> tuple[int | None, str | None]:
    """Extract numeric average check in RUB and preserve normalized text.

    For price ranges (e.g. '500–1000 ₽'), returns the integer midpoint.
    """
    cleaned = re.sub(r"\s+", " ", text.strip())
    if not cleaned:
        return None, None

    numbers: list[int] = []
    for match in _AVG_CHECK_NUM_RE.findall(cleaned):
        digits = re.sub(r"\s+", "", match)
        if digits.isdigit():
            numbers.append(int(digits))

    if not numbers:
        return None, cleaned
    if len(numbers) == 1:
        return numbers[0], cleaned
    return (numbers[0] + numbers[1]) // 2, cleaned


def _format_schedule_summary(schedule: Any) -> str | None:
    """Format 2GIS schedule dict into a compact human-readable summary."""
    if not isinstance(schedule, dict) or not schedule:
        return None
    if schedule.get("is_24x7"):
        return "Круглосуточно"
    comment = schedule.get("comment")
    if isinstance(comment, str) and comment.strip():
        return comment.strip()

    day_order = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    day_ranges: list[tuple[str, str]] = []
    for day in day_order:
        day_info = schedule.get(day)
        if not isinstance(day_info, dict):
            continue
        hours = day_info.get("working_hours")
        if not isinstance(hours, list) or not hours:
            continue
        first = hours[0]
        if isinstance(first, dict) and first.get("from") and first.get("to"):
            day_ranges.append((day, f"{first['from']}–{first['to']}"))

    if not day_ranges:
        return None
    unique_ranges = {rng for _, rng in day_ranges}
    if len(day_ranges) == 7 and len(unique_ranges) == 1:
        return f"Ежедневно {day_ranges[0][1]}"
    return "; ".join(f"{day}: {rng}" for day, rng in day_ranges)


def _parse_catalog_item(
    item: dict[str, Any],
) -> tuple[str | None, float | None, float | None, SourceMetadata]:
    """Extract address, coordinates, and SourceMetadata from a 2GIS Catalog item."""
    address = item.get("full_address_name") or item.get("address_name")
    parsed_address = address.strip() if isinstance(address, str) and address.strip() else None

    point = item.get("point") if isinstance(item.get("point"), dict) else {}
    lat = float(point["lat"]) if point.get("lat") is not None else None
    lon = float(point["lon"]) if point.get("lon") is not None else None

    org = item.get("org") if isinstance(item.get("org"), dict) else {}
    external_org_id = str(org["id"]) if org.get("id") is not None else None
    org_name = org.get("name").strip() if isinstance(org.get("name"), str) else None
    branch_count = int(org["branch_count"]) if org.get("branch_count") is not None else None

    rubrics: list[str] = []
    for rubric in item.get("rubrics") or []:
        if isinstance(rubric, dict) and isinstance(rubric.get("name"), str):
            name = rubric["name"].strip()
            if name:
                rubrics.append(name)

    schedule_summary = _format_schedule_summary(item.get("schedule"))

    avg_check_rub: int | None = None
    avg_check_text: str | None = None
    attributes: list[str] = []

    for group in item.get("attribute_groups") or []:
        if not isinstance(group, dict):
            continue
        for attr in group.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            attr_name = attr.get("name")
            attr_tag = attr.get("tag")
            if not isinstance(attr_name, str) or not attr_name.strip():
                continue
            clean_name = re.sub(r"\s+", " ", attr_name.strip())
            is_avg_price = attr_tag == "food_service_avg_price" or (
                "средний чек" in clean_name.lower()
            )
            if is_avg_price and avg_check_text is None:
                avg_check_rub, avg_check_text = _extract_average_check(clean_name)
            else:
                attributes.append(clean_name)

    metadata = SourceMetadata(
        external_org_id=external_org_id,
        org_name=org_name,
        branch_count=branch_count,
        average_check_rub=avg_check_rub,
        average_check_text=avg_check_text,
        rubrics=rubrics,
        schedule_summary=schedule_summary,
        attributes=attributes,
    )
    return parsed_address, lat, lon, metadata


def _map_review(raw: dict[str, Any]) -> NormalizedReview:
    if "id" not in raw or "rating" not in raw:
        raise ProviderParseError("2GIS review item is missing required 'id' or 'rating' field.")

    raw_text = raw.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else None
    if text == "":
        text = None

    published_at = _parse_dt(raw.get("date_created"))
    edited_at = _parse_dt(raw.get("date_edited"))
    if edited_at is not None and published_at is not None and edited_at == published_at:
        edited_at = None

    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    raw_name = user.get("name") or user.get("first_name")
    author_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    author_avatar_url = _pick_preview_url(
        user.get("photo_preview_urls"),
        ("url", "640x", "320x", "1920x", "64x64"),
    )

    extra: dict[str, Any] = {}
    for key in ("likes_count", "comments_count", "is_hidden", "hiding_reason", "is_rated"):
        if key in raw and raw[key] is not None:
            extra[key] = raw[key]

    author_meta = AuthorMeta(
        badges=_extract_badges(raw.get("trust_factors")),
        reviews_count=user.get("reviews_count"),
        source_platform=raw.get("provider"),
        extra=extra,
    )

    photos: list[ReviewPhoto] = []
    for photo_item in raw.get("photos") or raw.get("media") or []:
        if not isinstance(photo_item, dict):
            continue
        preview_urls = photo_item.get("preview_urls")
        full_url = photo_item.get("url")
        if not isinstance(full_url, str) or not full_url.strip():
            full_url = _pick_preview_url(preview_urls, ("url", "1920x", "640x", "320x"))
        else:
            full_url = full_url.strip()
        if not full_url:
            continue
        preview_url = _pick_preview_url(preview_urls, ("320x", "640x", "64x64", "url"))
        photos.append(ReviewPhoto(url=full_url, preview_url=preview_url))

    official_reply: OfficialReply | None = None
    ans = raw.get("official_answer")
    if isinstance(ans, dict):
        ans_text = ans.get("text")
        if isinstance(ans_text, str) and ans_text.strip():
            ans_author = ans.get("org_name")
            official_reply = OfficialReply(
                text=ans_text.strip(),
                replied_at=_parse_dt(ans.get("date_created")),
                author_name=(
                    ans_author.strip()
                    if isinstance(ans_author, str) and ans_author.strip()
                    else None
                ),
            )

    return NormalizedReview(
        external_review_id=str(raw["id"]),
        rating=int(raw["rating"]),
        text=text,
        published_at=published_at,
        edited_at=edited_at,
        author_name=author_name,
        author_avatar_url=author_avatar_url,
        author_meta=author_meta,
        photos=photos,
        official_reply=official_reply,
        raw_payload=dict(raw),
    )


class TwoGisProvider(BaseReviewProvider):
    """Provider fetching branch summary, extended metadata, and reviews from 2GIS APIs."""

    provider = ProviderType.TWOGIS
    supports_streaming = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        catalog_api_key: str | None = None,
        timeout_sec: float | None = None,
        page_delay_sec: float = 0.25,
        max_retries: int = 3,
        retry_wait_sec: float = 0.5,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key or settings.TWOGIS_API_KEY or DEFAULT_TWOGIS_PUBLIC_KEY
        self.catalog_api_key = (
            (catalog_api_key or None)
            if catalog_api_key is not None
            else settings.TWOGIS_CATALOG_API_KEY
        )
        self.timeout_sec = (
            timeout_sec if timeout_sec is not None else settings.DEFAULT_REQUEST_TIMEOUT_SEC
        )
        self.page_delay_sec = page_delay_sec
        self.max_retries = max(1, max_retries)
        self.retry_wait_sec = retry_wait_sec
        self._client = client

    def _default_headers(self) -> dict[str, str]:
        return {
            "Origin": "https://2gis.ru",
            "Referer": "https://2gis.ru/",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    async def _request_json_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        wait_strategy = (
            wait_exponential(
                multiplier=self.retry_wait_sec,
                min=self.retry_wait_sec,
                max=max(self.retry_wait_sec * 4, self.retry_wait_sec),
            )
            if self.retry_wait_sec > 0
            else wait_none()
        )
        retryer = AsyncRetrying(
            stop=stop_after_attempt(self.max_retries),
            wait=wait_strategy,
            retry=retry_if_exception_type(
                (RateLimitError, ProviderTimeoutError, _RetryableHttpError)
            ),
            reraise=True,
        )

        async for attempt in retryer:
            with attempt:
                try:
                    response = await client.get(
                        url,
                        params=params,
                        headers=self._default_headers(),
                    )
                except httpx.TimeoutException as exc:
                    raise ProviderTimeoutError(f"2GIS request timed out for {url}: {exc}") from exc
                except httpx.TransportError as exc:
                    raise _RetryableHttpError(f"2GIS transport error for {url}: {exc}") from exc
                except httpx.HTTPError as exc:
                    raise ProviderError(f"2GIS HTTP request failed for {url}: {exc}") from exc

                if response.status_code == 429:
                    raise RateLimitError("2GIS API rate limit exceeded (HTTP 429).")
                if response.status_code in _RETRYABLE_STATUS_CODES:
                    raise _RetryableHttpError(
                        f"2GIS API returned HTTP {response.status_code} for {url}",
                        code=f"HTTP_{response.status_code}",
                    )
                if response.status_code >= 400:
                    raise ProviderError(
                        f"2GIS API returned HTTP {response.status_code} for {url}",
                        code=f"HTTP_{response.status_code}",
                    )

                try:
                    payload = response.json()
                except ValueError as exc:
                    raise ProviderParseError(
                        f"Invalid JSON returned by 2GIS API for {url}"
                    ) from exc

                if not isinstance(payload, dict):
                    raise ProviderParseError("Expected JSON object from 2GIS API.")
                return payload

        raise ProviderError(f"2GIS request exhausted retries for {url}")

    async def _fetch_ratings_data(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> tuple[dict[str, int], int | None]:
        url = f"https://public-api.reviews.2gis.com/2.0/objects/{external_place_id}/ratings"
        payload = await self._request_json_with_retry(client, url, params={"key": self.api_key})
        return _parse_rating_breakdown(payload)

    async def _fetch_summary_text(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> str | None:
        url = f"https://public-api.reviews.2gis.com/2.0/objects/{external_place_id}/summary"
        payload = await self._request_json_with_retry(
            client,
            url,
            params={"locale": "ru_RU", "key": self.api_key},
        )
        text = payload.get("text")
        return text.strip() if isinstance(text, str) and text.strip() else None

    async def _fetch_facts(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> list[ReviewFact]:
        url = f"https://public-api.reviews.2gis.com/2.0/objects/branch/{external_place_id}/facts"
        payload = await self._request_json_with_retry(
            client,
            url,
            params={"is_advertiser": "false", "locale": "ru_RU", "key": self.api_key},
        )
        return _parse_facts(payload)

    async def _fetch_catalog_raw_item(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> dict[str, Any] | None:
        if not self.catalog_api_key:
            return None
        url = "https://catalog.api.2gis.com/3.0/items/byid"
        params = {
            "id": external_place_id,
            "fields": _CATALOG_BYID_FIELDS,
            "key": self.catalog_api_key,
        }
        payload = await self._request_json_with_retry(client, url, params=params)
        meta = payload.get("meta")
        if isinstance(meta, dict) and meta.get("code") not in (None, 200):
            raise ProviderError(
                f"2GIS catalog API returned meta.code={meta.get('code')}",
                code=f"CATALOG_{meta.get('code')}",
            )
        items = (payload.get("result") or {}).get("items") or []
        if not items or not isinstance(items[0], dict):
            return None
        return items[0]

    async def _collect_auxiliary_metadata(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
        canonical_url: str,
    ) -> tuple[dict[str, int], int | None, str | None, float | None, float | None, SourceMetadata]:
        """Concurrently fetch best-effort auxiliary endpoints for summary enrichment."""
        aux_tasks: list[Any] = [
            self._fetch_ratings_data(client, external_place_id),
            self._fetch_summary_text(client, external_place_id),
            self._fetch_facts(client, external_place_id),
        ]
        if self.catalog_api_key:
            aux_tasks.append(self._fetch_catalog_raw_item(client, external_place_id))

        aux_results = await asyncio.gather(*aux_tasks, return_exceptions=True)

        rating_breakdown: dict[str, int] = {}
        ratings_count: int | None = None
        if isinstance(aux_results[0], BaseException):
            logger.warning(
                "2GIS ratings fetch failed for %s: %s",
                external_place_id,
                aux_results[0],
            )
        else:
            rating_breakdown, ratings_count = aux_results[0]

        ai_summary: str | None = None
        if isinstance(aux_results[1], BaseException):
            logger.warning(
                "2GIS summary fetch failed for %s: %s",
                external_place_id,
                aux_results[1],
            )
        else:
            ai_summary = aux_results[1]

        facts: list[ReviewFact] = []
        if isinstance(aux_results[2], BaseException):
            logger.warning("2GIS facts fetch failed for %s: %s", external_place_id, aux_results[2])
        else:
            facts = aux_results[2]

        parsed_address: str | None = None
        lat: float | None = None
        lon: float | None = None
        source_metadata = SourceMetadata()

        if self.catalog_api_key:
            cat_result = aux_results[3]
            if isinstance(cat_result, BaseException):
                logger.warning(
                    "2GIS catalog fetch failed for %s: %s",
                    external_place_id,
                    cat_result,
                )
            elif isinstance(cat_result, dict):
                parsed_address, lat, lon, source_metadata = _parse_catalog_item(cat_result)

        source_metadata.ai_summary = ai_summary
        source_metadata.facts = facts

        if lat is None or lon is None:
            try:
                resolved_url = parse_canonical_url(canonical_url)
                if lat is None:
                    lat = resolved_url.latitude
                if lon is None:
                    lon = resolved_url.longitude
            except InvalidUrlError:
                pass

        return rating_breakdown, ratings_count, parsed_address, lat, lon, source_metadata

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
        """Yield 2GIS review pages starting from start_offset for resumable syncing."""
        normalized_since = (
            since_dt.replace(tzinfo=UTC)
            if since_dt is not None and since_dt.tzinfo is None
            else since_dt.astimezone(UTC)
            if since_dt is not None
            else None
        )

        if self._client is not None:
            async for page in self._iter_pages_with_client(
                self._client,
                external_place_id,
                canonical_url,
                start_offset=start_offset,
                since_dt=normalized_since,
                max_reviews=max_reviews,
            ):
                yield page
            return

        async with httpx.AsyncClient(timeout=self.timeout_sec) as owned_client:
            async for page in self._iter_pages_with_client(
                owned_client,
                external_place_id,
                canonical_url,
                start_offset=start_offset,
                since_dt=normalized_since,
                max_reviews=max_reviews,
            ):
                yield page

    async def _iter_pages_with_client(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
        canonical_url: str,
        *,
        start_offset: int,
        since_dt: datetime | None,
        max_reviews: int | None,
    ) -> AsyncIterator[ReviewPage]:
        base_reviews_url = (
            f"https://public-api.reviews.2gis.com/3.0/branches/{external_place_id}/reviews"
        )

        # Fetch auxiliary enrichment alongside or before first page so page 0 carries full summary.
        aux_task = asyncio.create_task(
            self._collect_auxiliary_metadata(client, external_place_id, canonical_url)
        )

        seen_ids: set[str] = set()
        total_emitted = 0
        offset = max(0, start_offset)
        next_link: str | None = None
        page_index = 0
        summary_attached = False
        aux_data: (
            tuple[
                dict[str, int], int | None, str | None, float | None, float | None, SourceMetadata
            ]
            | None
        ) = None

        try:
            while True:
                if max_reviews is not None and max_reviews <= 0:
                    if aux_data is None:
                        aux_data = await aux_task
                    (
                        rating_breakdown,
                        ratings_count,
                        parsed_address,
                        lat,
                        lon,
                        source_metadata,
                    ) = aux_data
                    empty_summary = NormalizedSummary(
                        provider=self.provider,
                        external_place_id=external_place_id,
                        canonical_url=canonical_url,
                        ratings_count=ratings_count,
                        parsed_address=parsed_address,
                        latitude=lat,
                        longitude=lon,
                        rating_breakdown=rating_breakdown,
                        metadata=source_metadata,
                    )
                    yield ReviewPage(
                        reviews=[],
                        offset=offset,
                        next_offset=offset,
                        has_more=False,
                        summary=empty_summary,
                    )
                    return

                if page_index > 0 and self.page_delay_sec > 0:
                    await asyncio.sleep(self.page_delay_sec)

                if next_link is not None:
                    payload = await self._request_json_with_retry(client, next_link)
                else:
                    params = {
                        "limit": _DEFAULT_PAGE_LIMIT,
                        "offset": offset,
                        "is_advertiser": "false",
                        "fields": _REVIEWS_FIELDS,
                        "sort_by": "date_edited",
                        "key": self.api_key,
                        "locale": "ru_RU",
                    }
                    payload = await self._request_json_with_retry(
                        client,
                        base_reviews_url,
                        params=params,
                    )

                meta = payload.get("meta")
                if not isinstance(meta, dict):
                    raise ProviderParseError("2GIS reviews response is missing 'meta' object.")

                reviews_raw = payload.get("reviews")
                if not isinstance(reviews_raw, list):
                    raise ProviderParseError("2GIS reviews response 'reviews' must be a list.")

                page_summary: NormalizedSummary | None = None
                if not summary_attached:
                    if aux_data is None:
                        aux_data = await aux_task
                    (
                        rating_breakdown,
                        ratings_count,
                        parsed_address,
                        lat,
                        lon,
                        source_metadata,
                    ) = aux_data
                    page_emojis = _parse_emojis(reviews_raw=reviews_raw)
                    page_meta = source_metadata.model_copy(update={"emojis": page_emojis})

                    branch_rating = meta.get("branch_rating")
                    rating_decimal = (
                        Decimal(str(branch_rating)) if branch_rating is not None else None
                    )
                    reviews_count_raw = meta.get("branch_reviews_count")
                    if reviews_count_raw is None:
                        reviews_count_raw = meta.get("total_count")
                    reviews_count = (
                        int(reviews_count_raw) if reviews_count_raw is not None else None
                    )

                    page_summary = NormalizedSummary(
                        provider=self.provider,
                        external_place_id=external_place_id,
                        canonical_url=canonical_url,
                        rating=rating_decimal,
                        ratings_count=ratings_count,
                        reviews_count=reviews_count,
                        parsed_address=parsed_address,
                        latitude=lat,
                        longitude=lon,
                        rating_breakdown=rating_breakdown,
                        metadata=page_meta,
                    )
                    summary_attached = True

                if not reviews_raw:
                    if page_index == 0:
                        yield ReviewPage(
                            reviews=[],
                            offset=offset,
                            next_offset=offset,
                            has_more=False,
                            summary=page_summary,
                        )
                    return

                page_reviews: list[NormalizedReview] = []
                reached_since_cutoff = False
                hit_max_reviews = False
                consumed_raw = 0

                for raw_item in reviews_raw:
                    consumed_raw += 1
                    if not isinstance(raw_item, dict):
                        raise ProviderParseError("2GIS review item must be a JSON object.")
                    try:
                        review = _map_review(raw_item)
                    except (KeyError, TypeError, ValueError, ValidationError) as exc:
                        raise ProviderParseError(
                            f"Failed to parse 2GIS review item: {exc}"
                        ) from exc

                    if review.external_review_id in seen_ids:
                        continue
                    seen_ids.add(review.external_review_id)

                    effective_dt = review.edited_at or review.published_at
                    if (
                        since_dt is not None
                        and effective_dt is not None
                        and effective_dt < since_dt
                    ):
                        reached_since_cutoff = True
                        continue

                    page_reviews.append(review)
                    total_emitted += 1
                    if max_reviews is not None and total_emitted >= max_reviews:
                        hit_max_reviews = True
                        break

                candidate_next = meta.get("next_link")
                has_next_link = isinstance(candidate_next, str) and bool(candidate_next.strip())
                total_count = meta.get("total_count")
                server_has_more = has_next_link or (
                    len(reviews_raw) >= _DEFAULT_PAGE_LIMIT
                    and (total_count is None or offset + len(reviews_raw) < int(total_count))
                )

                if hit_max_reviews:
                    next_offset = offset + consumed_raw
                    has_more = server_has_more or (consumed_raw < len(reviews_raw))
                    yield ReviewPage(
                        reviews=page_reviews,
                        offset=offset,
                        next_offset=next_offset,
                        has_more=has_more,
                        summary=page_summary,
                        reached_since_cutoff=reached_since_cutoff,
                    )
                    return

                next_offset = offset + len(reviews_raw)
                if reached_since_cutoff:
                    yield ReviewPage(
                        reviews=page_reviews,
                        offset=offset,
                        next_offset=next_offset,
                        has_more=False,
                        summary=page_summary,
                        reached_since_cutoff=True,
                    )
                    return

                yield ReviewPage(
                    reviews=page_reviews,
                    offset=offset,
                    next_offset=next_offset,
                    has_more=server_has_more,
                    summary=page_summary,
                    reached_since_cutoff=False,
                )

                if not server_has_more:
                    return

                next_link = candidate_next.strip() if has_next_link else None
                offset = next_offset
                page_index += 1
        finally:
            if not aux_task.done():
                aux_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await aux_task

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Fetch branch summary, extended metadata, and reviews from 2GIS."""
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
        if collected:
            summary.metadata.emojis = _parse_emojis(
                reviews_raw=[rev.raw_payload for rev in collected]
            )
        return ProviderFetchResult(summary=summary, reviews=collected)

    async def discover_branches(
        self,
        external_place_id: str,
        *,
        limit: int = 50,
    ) -> list[BranchCandidate]:
        """Discover sibling branches belonging to the same 2GIS organization."""
        if not self.catalog_api_key:
            logger.warning(
                "2GIS catalog API key is not configured; cannot discover branches for %s.",
                external_place_id,
            )
            return []

        if self._client is not None:
            return await self._discover_branches_with_client(
                self._client,
                external_place_id,
                limit=limit,
            )

        async with httpx.AsyncClient(timeout=self.timeout_sec) as owned_client:
            return await self._discover_branches_with_client(
                owned_client,
                external_place_id,
                limit=limit,
            )

    async def _discover_branches_with_client(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
        *,
        limit: int,
    ) -> list[BranchCandidate]:
        if limit <= 0:
            return []

        try:
            root_item = await self._fetch_catalog_raw_item(client, external_place_id)
        except ProviderError as exc:
            logger.warning("2GIS catalog lookup failed for %s: %s", external_place_id, exc)
            return []

        if root_item is None:
            return []

        org = root_item.get("org") if isinstance(root_item.get("org"), dict) else {}
        org_id = str(org["id"]) if org.get("id") is not None else None
        if not org_id:
            return [self._item_to_branch_candidate(root_item, org_id=None)]

        region_id = root_item.get("region_id")
        candidates: list[BranchCandidate] = []
        seen_ids: set[str] = set()
        page = 1
        # 2GIS Places API v3 restricts page_size to 1..10.
        page_size = min(10, limit)

        while len(candidates) < limit:
            url = "https://catalog.api.2gis.com/3.0/items"
            params: dict[str, Any] = {
                "org_id": org_id,
                "page_size": page_size,
                "page": page,
                "fields": _CATALOG_BRANCHES_FIELDS,
                "key": self.catalog_api_key,
            }
            if region_id is not None:
                params["region_id"] = region_id

            try:
                payload = await self._request_json_with_retry(client, url, params=params)
            except ProviderError as exc:
                logger.warning("2GIS org branches query failed for org_id=%s: %s", org_id, exc)
                break

            meta = payload.get("meta")
            if isinstance(meta, dict) and meta.get("code") not in (None, 200):
                logger.warning(
                    "2GIS org branches API error for org_id=%s: meta.code=%s",
                    org_id,
                    meta.get("code"),
                )
                break

            result = payload.get("result") or {}
            items = result.get("items") or []
            if not items:
                break

            for item in items:
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                branch_id = str(item["id"])
                if branch_id in seen_ids:
                    continue
                seen_ids.add(branch_id)
                candidates.append(self._item_to_branch_candidate(item, org_id=org_id))
                if len(candidates) >= limit:
                    break

            total = result.get("total")
            if len(items) < page_size or (total is not None and page * page_size >= int(total)):
                break
            page += 1

        return candidates

    def _item_to_branch_candidate(
        self,
        item: dict[str, Any],
        *,
        org_id: str | None,
    ) -> BranchCandidate:
        branch_id = str(item["id"])
        name = (item.get("name") or f"Branch {branch_id}").strip()
        address = item.get("full_address_name") or item.get("address_name")
        clean_address = address.strip() if isinstance(address, str) and address.strip() else None

        point = item.get("point") if isinstance(item.get("point"), dict) else {}
        lat = float(point["lat"]) if point.get("lat") is not None else None
        lon = float(point["lon"]) if point.get("lon") is not None else None

        reviews_info = item.get("reviews") if isinstance(item.get("reviews"), dict) else {}
        raw_rating = reviews_info.get("general_rating")
        rating = Decimal(str(raw_rating)) if raw_rating is not None else None
        raw_rev_count = reviews_info.get("general_review_count")
        reviews_count = int(raw_rev_count) if raw_rev_count is not None else None

        canonical_url = (
            f"https://2gis.ru/firm/{branch_id}/{lon},{lat}"
            if lat is not None and lon is not None
            else f"https://2gis.ru/firm/{branch_id}"
        )

        return BranchCandidate(
            provider=self.provider,
            external_place_id=branch_id,
            external_org_id=org_id,
            name=name,
            address=clean_address,
            latitude=lat,
            longitude=lon,
            rating=rating,
            reviews_count=reviews_count,
            canonical_url=canonical_url,
        )
