"""Repository helpers for synchronization run history."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from reviews_agg.db.models import LocationSource, ProviderType, SyncMode, SyncRun, SyncStatus


async def create_sync_run(
    session: AsyncSession,
    *,
    location_source_id: UUID,
    mode: SyncMode,
    status: SyncStatus,
    fetched_count: int = 0,
    inserted_count: int = 0,
    updated_count: int = 0,
    deleted_count: int = 0,
    pages_processed: int = 0,
    stop_reason: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    duration_ms: int = 0,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> SyncRun:
    """Create and flush a SyncRun audit record."""
    sync_run = SyncRun(
        location_source_id=location_source_id,
        mode=mode,
        status=status,
        fetched_count=fetched_count,
        inserted_count=inserted_count,
        updated_count=updated_count,
        deleted_count=deleted_count,
        pages_processed=pages_processed,
        stop_reason=stop_reason,
        error_code=error_code,
        error_message=error_message,
        duration_ms=duration_ms,
        finished_at=finished_at,
    )
    if started_at is not None:
        sync_run.started_at = started_at
    session.add(sync_run)
    await session.flush()
    return sync_run


async def list_sync_runs(
    session: AsyncSession,
    location_id: UUID,
    limit: int = 20,
) -> list[tuple[SyncRun, ProviderType]]:
    """List recent synchronization runs for a location ordered newest first."""
    stmt = (
        select(SyncRun, LocationSource.provider)
        .join(LocationSource, SyncRun.location_source_id == LocationSource.id)
        .where(LocationSource.location_id == location_id)
        .order_by(SyncRun.started_at.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows]
