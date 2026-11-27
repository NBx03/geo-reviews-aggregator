"""2GIS reviews provider using the public 2GIS reviews and ratings APIs."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import ValidationError

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    BaseReviewProvider,
    InvalidUrlError,
    ProviderError,
    ProviderParseError,
    ProviderTimeoutError,
    RateLimitError,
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

DEFAULT_TWOGIS_PUBLIC_KEY = "6e7e1929-4ea9-4a5d-8c05-d601860389bd"
_REVIEWS_FIELDS = (
    "meta.providers,meta.branch_rating,meta.branch_reviews_count,"
    "meta.total_count,reviews.hiding_reason,reviews.emojis,reviews.trust_factors"
)
_CATALOG_FIELDS = "items.point,items.address_name,items.full_address_name"
_DEFAULT_PAGE_LIMIT = 50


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
    """Provider fetching branch summary and reviews from 2GIS public APIs."""

    provider = ProviderType.TWOGIS

    def __init__(
        self,
        *,
        api_key: str | None = None,
        catalog_api_key: str | None = None,
        timeout_sec: float | None = None,
        page_delay_sec: float = 0.25,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key or settings.TWOGIS_API_KEY or DEFAULT_TWOGIS_PUBLIC_KEY
        self.catalog_api_key = catalog_api_key or settings.TWOGIS_CATALOG_API_KEY
        self.timeout_sec = (
            timeout_sec if timeout_sec is not None else settings.DEFAULT_REQUEST_TIMEOUT_SEC
        )
        self.page_delay_sec = page_delay_sec
        self._client = client

    def _default_headers(self) -> dict[str, str]:
        return {
            "Origin": "https://2gis.ru",
            "Referer": "https://2gis.ru/",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    async def _get_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await client.get(url, params=params, headers=self._default_headers())
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"2GIS request timed out for {url}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"2GIS HTTP request failed for {url}: {exc}") from exc

        if response.status_code == 429:
            raise RateLimitError("2GIS API rate limit exceeded (HTTP 429).")
        if response.status_code >= 400:
            raise ProviderError(
                f"2GIS API returned HTTP {response.status_code} for {url}",
                code=f"HTTP_{response.status_code}",
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderParseError(f"Invalid JSON returned by 2GIS API for {url}") from exc

        if not isinstance(payload, dict):
            raise ProviderParseError("Expected JSON object from 2GIS API.")
        return payload

    async def _fetch_ratings_count(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> int | None:
        url = f"https://public-api.reviews.2gis.com/2.0/objects/{external_place_id}/ratings"
        payload = await self._get_json(client, url, params={"key": self.api_key})
        ratings = payload.get("ratings")
        if not isinstance(ratings, dict):
            return None
        try:
            return sum(int(count) for count in ratings.values())
        except (TypeError, ValueError) as exc:
            raise ProviderParseError("Invalid ratings breakdown in 2GIS ratings response.") from exc

    async def _fetch_catalog_best_effort(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
    ) -> tuple[str | None, float | None, float | None]:
        url = "https://catalog.api.2gis.com/3.0/items/byid"
        params = {
            "id": external_place_id,
            "fields": _CATALOG_FIELDS,
            "key": self.catalog_api_key,
        }
        try:
            response = await client.get(url, params=params, headers=self._default_headers())
            if response.status_code != 200:
                return None, None, None
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None, None, None

        if not isinstance(payload, dict):
            return None, None, None
        meta = payload.get("meta")
        if isinstance(meta, dict) and meta.get("code") not in (None, 200):
            return None, None, None

        items = (payload.get("result") or {}).get("items") or []
        if not items or not isinstance(items[0], dict):
            return None, None, None

        item = items[0]
        address = item.get("full_address_name") or item.get("address_name")
        parsed_address = (
            address.strip() if isinstance(address, str) and address.strip() else None
        )
        point = item.get("point") if isinstance(item.get("point"), dict) else {}
        lat = float(point["lat"]) if point.get("lat") is not None else None
        lon = float(point["lon"]) if point.get("lon") is not None else None
        return parsed_address, lat, lon

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Fetch branch summary and reviews from 2GIS."""
        normalized_since = (
            since_dt.replace(tzinfo=UTC)
            if since_dt is not None and since_dt.tzinfo is None
            else since_dt.astimezone(UTC)
            if since_dt is not None
            else None
        )

        if self._client is not None:
            return await self._fetch_with_client(
                self._client,
                external_place_id,
                canonical_url,
                since_dt=normalized_since,
                max_reviews=max_reviews,
            )

        async with httpx.AsyncClient(timeout=self.timeout_sec) as owned_client:
            return await self._fetch_with_client(
                owned_client,
                external_place_id,
                canonical_url,
                since_dt=normalized_since,
                max_reviews=max_reviews,
            )

    async def _fetch_with_client(
        self,
        client: httpx.AsyncClient,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None,
        max_reviews: int | None,
    ) -> ProviderFetchResult:
        base_reviews_url = (
            f"https://public-api.reviews.2gis.com/3.0/branches/{external_place_id}/reviews"
        )

        collected: list[NormalizedReview] = []
        seen_ids: set[str] = set()
        first_meta: dict[str, Any] = {}

        offset = 0
        next_link: str | None = None
        page_index = 0

        while True:
            if max_reviews is not None and max_reviews <= 0:
                break

            if page_index > 0 and self.page_delay_sec > 0:
                await asyncio.sleep(self.page_delay_sec)

            if next_link is not None:
                payload = await self._get_json(client, next_link)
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
                payload = await self._get_json(client, base_reviews_url, params=params)

            meta = payload.get("meta")
            if not isinstance(meta, dict):
                raise ProviderParseError("2GIS reviews response is missing 'meta' object.")
            if page_index == 0:
                first_meta = meta

            reviews_raw = payload.get("reviews")
            if not isinstance(reviews_raw, list):
                raise ProviderParseError("2GIS reviews response 'reviews' must be a list.")
            if not reviews_raw:
                break

            stop_pagination = False
            for raw_item in reviews_raw:
                if not isinstance(raw_item, dict):
                    raise ProviderParseError("2GIS review item must be a JSON object.")
                try:
                    review = _map_review(raw_item)
                except (KeyError, TypeError, ValueError, ValidationError) as exc:
                    raise ProviderParseError(f"Failed to parse 2GIS review item: {exc}") from exc

                if review.external_review_id in seen_ids:
                    continue
                seen_ids.add(review.external_review_id)

                effective_dt = review.edited_at or review.published_at
                if since_dt is not None and effective_dt is not None and effective_dt < since_dt:
                    stop_pagination = True
                    continue

                collected.append(review)
                if max_reviews is not None and len(collected) >= max_reviews:
                    collected = collected[:max_reviews]
                    stop_pagination = True
                    break

            if stop_pagination:
                break

            candidate_next = meta.get("next_link")
            if isinstance(candidate_next, str) and candidate_next.strip():
                next_link = candidate_next.strip()
                page_index += 1
                continue

            if len(reviews_raw) < _DEFAULT_PAGE_LIMIT:
                break

            total_count = meta.get("total_count")
            if total_count is not None and offset + len(reviews_raw) >= int(total_count):
                break

            next_link = None
            offset += _DEFAULT_PAGE_LIMIT
            page_index += 1

        # /2.0/objects/{id}/ratings counts rated 2GIS evaluations only, whereas
        # branch_reviews_count in /3.0/branches/{id}/reviews also includes unrated
        # and partner reviews (e.g. Flamp/Otello), so ratings_count can be < reviews_count.
        ratings_count = await self._fetch_ratings_count(client, external_place_id)
        if self.catalog_api_key:
            parsed_address, lat, lon = await self._fetch_catalog_best_effort(
                client,
                external_place_id,
            )
        else:
            parsed_address, lat, lon = None, None, None

        if lat is None or lon is None:
            try:
                resolved_url = parse_canonical_url(canonical_url)
                if lat is None:
                    lat = resolved_url.latitude
                if lon is None:
                    lon = resolved_url.longitude
            except InvalidUrlError:
                pass

        branch_rating = first_meta.get("branch_rating")
        rating_decimal = Decimal(str(branch_rating)) if branch_rating is not None else None
        reviews_count_raw = first_meta.get("branch_reviews_count")
        if reviews_count_raw is None:
            reviews_count_raw = first_meta.get("total_count")
        reviews_count = int(reviews_count_raw) if reviews_count_raw is not None else None

        summary = NormalizedSummary(
            provider=self.provider,
            external_place_id=external_place_id,
            canonical_url=canonical_url,
            rating=rating_decimal,
            ratings_count=ratings_count,
            reviews_count=reviews_count,
            parsed_address=parsed_address,
            latitude=lat,
            longitude=lon,
        )
        return ProviderFetchResult(summary=summary, reviews=collected)
