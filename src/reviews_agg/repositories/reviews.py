"""Repository helpers for querying, versioning, soft-deleting, and upserting reviews."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from reviews_agg.db.models import (
    LocationSource,
    ProviderType,
    Review,
    ReviewChangeType,
    ReviewHistory,
)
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
    """Count active reviews with non-empty text for a given location source."""
    stmt = select(func.count(Review.id)).where(
        Review.location_source_id == location_source_id,
        Review.is_deleted_at_source.is_(False),
        Review.text.is_not(None),
        func.btrim(Review.text) != "",
    )
    return int((await session.execute(stmt)).scalar_one())


async def bulk_upsert_reviews(
    session: AsyncSession,
    location_source_id: UUID,
    reviews: Sequence[NormalizedReview],
    chunk_size: int = 500,
    *,
    record_history: bool = True,
) -> tuple[int, int]:
    """Idempotently upsert normalized reviews, record change history, and return counts."""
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
        rows: list[dict[str, Any]] = []
        reply_by_ext: dict[str, dict[str, Any] | None] = {}

        for item in chunk:
            reply_dict = (
                item.official_reply.model_dump(mode="json")
                if item.official_reply is not None
                else None
            )
            reply_by_ext[item.external_review_id] = reply_dict
            rows.append(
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
                    "official_reply": reply_dict,
                    "raw_payload": item.raw_payload,
                    "is_deleted_at_source": False,
                    "deleted_at_source_at": None,
                }
            )

        history_entries: list[ReviewHistory] = []
        if record_history:
            chunk_ext_ids = [item.external_review_id for item in chunk]
            existing_stmt = select(Review).where(
                Review.location_source_id == location_source_id,
                Review.external_review_id.in_(chunk_ext_ids),
            )
            existing_rows = (await session.execute(existing_stmt)).scalars().all()
            existing_by_ext = {row.external_review_id: row for row in existing_rows}

            for item in chunk:
                existing = existing_by_ext.get(item.external_review_id)
                if existing is None:
                    continue

                new_reply = reply_by_ext[item.external_review_id]
                changed_fields: list[str] = []
                if existing.rating != item.rating:
                    changed_fields.append("rating")
                if existing.text != item.text:
                    changed_fields.append("text")
                if existing.official_reply != new_reply:
                    changed_fields.append("official_reply")

                was_deleted = existing.is_deleted_at_source
                if was_deleted:
                    changed_fields.append("is_deleted_at_source")

                if changed_fields:
                    change_type = (
                        ReviewChangeType.RESTORED_AT_SOURCE
                        if was_deleted
                        else ReviewChangeType.UPDATED
                    )
                    history_entries.append(
                        ReviewHistory(
                            review_id=existing.id,
                            location_source_id=location_source_id,
                            external_review_id=item.external_review_id,
                            change_type=change_type,
                            changed_fields=changed_fields,
                            old_rating=existing.rating,
                            new_rating=item.rating,
                            old_text=existing.text,
                            new_text=item.text,
                            old_official_reply=existing.official_reply,
                            new_official_reply=new_reply,
                        )
                    )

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
            "is_deleted_at_source": False,
            "deleted_at_source_at": None,
            "fetched_at": func.now(),
            "updated_at": func.now(),
        }

        distinct_conditions = [
            getattr(Review, field).is_distinct_from(getattr(excluded, field))
            for field in _SIGNIFICANT_REVIEW_FIELDS
        ]

        upsert_stmt = stmt.on_conflict_do_update(
            index_elements=["location_source_id", "external_review_id"],
            set_=update_values,
            where=or_(*distinct_conditions, Review.is_deleted_at_source.is_(True)),
        ).returning(text("(xmax = 0) AS is_inserted"))

        result = await session.execute(upsert_stmt)
        for is_inserted in result.scalars():
            if is_inserted:
                inserted_count += 1
            else:
                updated_count += 1

        if history_entries:
            session.add_all(history_entries)
            await session.flush()

    return inserted_count, updated_count


async def mark_missing_reviews_deleted(
    session: AsyncSession,
    location_source_id: UUID,
    seen_external_ids: set[str],
) -> int:
    """Soft-delete active reviews absent from a full sync and append history records."""
    conditions = [
        Review.location_source_id == location_source_id,
        Review.is_deleted_at_source.is_(False),
    ]
    if seen_external_ids:
        conditions.append(Review.external_review_id.not_in(seen_external_ids))

    missing_rows = (await session.execute(select(Review).where(*conditions))).scalars().all()
    if not missing_rows:
        return 0

    now = datetime.now(UTC)
    missing_ids = [row.id for row in missing_rows]
    history_entries = [
        ReviewHistory(
            review_id=row.id,
            location_source_id=location_source_id,
            external_review_id=row.external_review_id,
            change_type=ReviewChangeType.DELETED_AT_SOURCE,
            changed_fields=["is_deleted_at_source"],
            old_rating=row.rating,
            new_rating=None,
            old_text=row.text,
            new_text=None,
            old_official_reply=row.official_reply,
            new_official_reply=None,
        )
        for row in missing_rows
    ]

    await session.execute(
        update(Review)
        .where(Review.id.in_(missing_ids))
        .values(is_deleted_at_source=True, deleted_at_source_at=now)
    )
    session.add_all(history_entries)
    await session.flush()
    return len(missing_rows)


async def list_reviews(
    session: AsyncSession,
    location_id: UUID,
    *,
    provider: ProviderType | None = None,
    rating_min: int | None = None,
    rating_max: int | None = None,
    has_reply: bool | None = None,
    include_deleted: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[tuple[Review, ProviderType]], int]:
    """List reviews for a location with optional filters and total count."""
    filters = [LocationSource.location_id == location_id]
    if not include_deleted:
        filters.append(Review.is_deleted_at_source.is_(False))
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


async def get_unanswered_negative_reviews(
    session: AsyncSession,
    location_id: UUID,
    *,
    max_rating: int = 3,
    limit: int = 5,
) -> tuple[list[tuple[Review, ProviderType]], int]:
    """Return active unanswered negative reviews and their total count for a location."""
    filters = [
        LocationSource.location_id == location_id,
        Review.is_deleted_at_source.is_(False),
        Review.rating <= max_rating,
        Review.official_reply.is_(None),
    ]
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
    )
    rows = (await session.execute(items_stmt)).all()
    return [(row[0], row[1]) for row in rows], total_count


async def count_unanswered_negative_by_locations(
    session: AsyncSession,
    location_ids: Sequence[UUID],
    *,
    max_rating: int = 3,
) -> dict[UUID, int]:
    """Count active unanswered negative reviews grouped by location_id."""
    if not location_ids:
        return {}
    stmt = (
        select(LocationSource.location_id, func.count(Review.id))
        .select_from(Review)
        .join(LocationSource, Review.location_source_id == LocationSource.id)
        .where(
            LocationSource.location_id.in_(list(location_ids)),
            Review.is_deleted_at_source.is_(False),
            Review.rating <= max_rating,
            Review.official_reply.is_(None),
        )
        .group_by(LocationSource.location_id)
    )
    rows = (await session.execute(stmt)).all()
    return {row[0]: int(row[1]) for row in rows}


async def count_deleted_reviews(session: AsyncSession, location_id: UUID) -> int:
    """Count reviews marked as deleted at the source platform for a location."""
    stmt = (
        select(func.count(Review.id))
        .select_from(Review)
        .join(LocationSource, Review.location_source_id == LocationSource.id)
        .where(
            LocationSource.location_id == location_id,
            Review.is_deleted_at_source.is_(True),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def list_review_history(
    session: AsyncSession,
    location_id: UUID,
    *,
    limit: int = 20,
) -> list[tuple[ReviewHistory, ProviderType]]:
    """List recent review change/deletion history entries for a location."""
    stmt = (
        select(ReviewHistory, LocationSource.provider)
        .join(LocationSource, ReviewHistory.location_source_id == LocationSource.id)
        .where(LocationSource.location_id == location_id)
        .order_by(ReviewHistory.recorded_at.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows]
