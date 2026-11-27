"""Repository helpers for querying and idempotently upserting reviews."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from reviews_agg.db.models import LocationSource, ProviderType, Review
from reviews_agg.schemas.domain import NormalizedReview

_SIGNIFICANT_REVIEW_FIELDS = (
    "rating",
    "text",
    "published_at",
    "edited_at",
    "author_name",
    "author_avatar_url",
    "author_meta",
    "photos",
    "official_reply",
)


async def get_latest_review_timestamp(
    session: AsyncSession,
    location_source_id: UUID,
) -> datetime | None:
    """Return the latest effective review timestamp (edited_at or published_at) for a source."""
    stmt = select(func.max(func.coalesce(Review.edited_at, Review.published_at))).where(
        Review.location_source_id == location_source_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def count_text_reviews(
    session: AsyncSession,
    location_source_id: UUID,
) -> int:
    """Count reviews with non-empty text for a given location source."""
    stmt = select(func.count(Review.id)).where(
        Review.location_source_id == location_source_id,
        Review.text.is_not(None),
        func.btrim(Review.text) != "",
    )
    return int((await session.execute(stmt)).scalar_one())


async def bulk_upsert_reviews(
    session: AsyncSession,
    location_source_id: UUID,
    reviews: Sequence[NormalizedReview],
    chunk_size: int = 500,
) -> tuple[int, int]:
    """Idempotently upsert normalized reviews and return exact (inserted, updated) counts."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive.")

    deduped: dict[str, NormalizedReview] = {}
    for review in reviews:
        deduped[review.external_review_id] = review

    unique_reviews = list(deduped.values())
    if not unique_reviews:
        return 0, 0

    inserted_count = 0
    updated_count = 0

    for start in range(0, len(unique_reviews), chunk_size):
        chunk = unique_reviews[start : start + chunk_size]
        rows: list[dict[str, Any]] = [
            {
                "location_source_id": location_source_id,
                "external_review_id": item.external_review_id,
                "rating": item.rating,
                "text": item.text,
                "published_at": item.published_at,
                "edited_at": item.edited_at,
                "author_name": item.author_name,
                "author_avatar_url": item.author_avatar_url,
                "author_meta": item.author_meta.model_dump(mode="json"),
                "photos": [photo.model_dump(mode="json") for photo in item.photos],
                "official_reply": (
                    item.official_reply.model_dump(mode="json")
                    if item.official_reply is not None
                    else None
                ),
                "raw_payload": item.raw_payload,
            }
            for item in chunk
        ]

        stmt = pg_insert(Review).values(rows)
        excluded = stmt.excluded

        update_values: dict[str, Any] = {
            "rating": excluded.rating,
            "text": excluded.text,
            "published_at": excluded.published_at,
            "edited_at": excluded.edited_at,
            "author_name": excluded.author_name,
            "author_avatar_url": excluded.author_avatar_url,
            "author_meta": excluded.author_meta,
            "photos": excluded.photos,
            "official_reply": excluded.official_reply,
            "raw_payload": excluded.raw_payload,
            "fetched_at": func.now(),
            "updated_at": func.now(),
        }

        distinct_conditions = [
            getattr(Review, field).is_distinct_from(getattr(excluded, field))
            for field in _SIGNIFICANT_REVIEW_FIELDS
        ]

        upsert_stmt = (
            stmt.on_conflict_do_update(
                index_elements=["location_source_id", "external_review_id"],
                set_=update_values,
                where=or_(*distinct_conditions),
            )
            .returning(text("(xmax = 0) AS is_inserted"))
        )

        result = await session.execute(upsert_stmt)
        for is_inserted in result.scalars():
            if is_inserted:
                inserted_count += 1
            else:
                updated_count += 1

    return inserted_count, updated_count


async def list_reviews(
    session: AsyncSession,
    location_id: UUID,
    *,
    provider: ProviderType | None = None,
    rating_min: int | None = None,
    rating_max: int | None = None,
    has_reply: bool | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[tuple[Review, ProviderType]], int]:
    """List reviews for a location with optional filters and total count."""
    filters = [LocationSource.location_id == location_id]
    if provider is not None:
        filters.append(LocationSource.provider == provider)
    if rating_min is not None:
        filters.append(Review.rating >= rating_min)
    if rating_max is not None:
        filters.append(Review.rating <= rating_max)
    if has_reply is True:
        filters.append(Review.official_reply.is_not(None))
    elif has_reply is False:
        filters.append(Review.official_reply.is_(None))

    count_stmt = (
        select(func.count(Review.id))
        .select_from(Review)
        .join(LocationSource, Review.location_source_id == LocationSource.id)
        .where(*filters)
    )
    total_count = int((await session.execute(count_stmt)).scalar_one())

    items_stmt = (
        select(Review, LocationSource.provider)
        .join(LocationSource, Review.location_source_id == LocationSource.id)
        .where(*filters)
        .order_by(Review.published_at.desc().nulls_last(), Review.fetched_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(items_stmt)).all()
    items = [(row[0], row[1]) for row in rows]
    return items, total_count
