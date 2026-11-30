"""Repository helpers for append-only source snapshots."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from reviews_agg.db.models import SourceSnapshot


async def create_source_snapshot(
    session: AsyncSession,
    *,
    location_source_id: UUID,
    sync_run_id: UUID | None = None,
    rating: Decimal | None = None,
    ratings_count: int | None = None,
    reviews_count: int | None = None,
    rating_breakdown: dict[str, int] | None = None,
    average_check_rub: int | None = None,
    facts_count: int = 0,
) -> SourceSnapshot:
    """Create and flush an append-only SourceSnapshot record."""
    snapshot = SourceSnapshot(
        location_source_id=location_source_id,
        sync_run_id=sync_run_id,
        rating=rating,
        ratings_count=ratings_count,
        reviews_count=reviews_count,
        rating_breakdown=dict(rating_breakdown or {}),
        average_check_rub=average_check_rub,
        facts_count=facts_count,
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


async def list_source_snapshots(
    session: AsyncSession,
    location_source_id: UUID,
    *,
    limit: int = 30,
) -> list[SourceSnapshot]:
    """List snapshots for a source ordered newest first."""
    stmt = (
        select(SourceSnapshot)
        .where(SourceSnapshot.location_source_id == location_source_id)
        .order_by(SourceSnapshot.captured_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_previous_and_latest_snapshots(
    session: AsyncSession,
    location_source_id: UUID,
) -> tuple[SourceSnapshot | None, SourceSnapshot | None]:
    """Return (previous_snapshot, latest_snapshot) for delta comparison."""
    latest_two = await list_source_snapshots(session, location_source_id, limit=2)
    if not latest_two:
        return None, None
    if len(latest_two) == 1:
        return None, latest_two[0]
    return latest_two[1], latest_two[0]


async def count_source_snapshots(
    session: AsyncSession,
    location_source_id: UUID,
) -> int:
    """Count total stored snapshots for a location source."""
    stmt = select(func.count(SourceSnapshot.id)).where(
        SourceSnapshot.location_source_id == location_source_id
    )
    return int((await session.execute(stmt)).scalar_one())
