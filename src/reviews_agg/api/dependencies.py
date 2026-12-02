"""FastAPI dependency providers and background sync task store."""

from collections import OrderedDict
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reviews_agg.db.session import async_session_factory
from reviews_agg.schemas.api import (
    OrganizationSyncResponse,
    SyncTaskStatusResponse,
)
from reviews_agg.schemas.domain import LocationSyncReport
from reviews_agg.services.analytics_service import AnalyticsService
from reviews_agg.services.query_service import ReviewQueryService
from reviews_agg.services.sync_service import SyncService


class SyncTaskStore:
    """In-memory bounded registry for tracking FastAPI background sync tasks."""

    def __init__(self, max_items: int = 500) -> None:
        self._max_items = max_items
        self._tasks: OrderedDict[UUID, SyncTaskStatusResponse] = OrderedDict()

    def create_task(
        self,
        *,
        task_type: Literal["location", "organization"],
        target: str,
    ) -> SyncTaskStatusResponse:
        task_id = uuid4()
        task = SyncTaskStatusResponse(
            task_id=task_id,
            task_type=task_type,
            target=target,
            status="pending",
            created_at=datetime.now(UTC),
        )
        self._tasks[task_id] = task
        while len(self._tasks) > self._max_items:
            self._tasks.popitem(last=False)
        return task

    def get_task(self, task_id: UUID) -> SyncTaskStatusResponse | None:
        return self._tasks.get(task_id)

    def mark_running(self, task_id: UUID) -> None:
        task = self._tasks.get(task_id)
        if task is not None:
            task.status = "running"
            task.started_at = datetime.now(UTC)

    def mark_completed(
        self,
        task_id: UUID,
        result: LocationSyncReport | OrganizationSyncResponse,
    ) -> None:
        task = self._tasks.get(task_id)
        if task is not None:
            task.status = "completed"
            task.finished_at = datetime.now(UTC)
            task.result = result

    def mark_failed(self, task_id: UUID, error: str) -> None:
        task = self._tasks.get(task_id)
        if task is not None:
            task.status = "failed"
            task.finished_at = datetime.now(UTC)
            task.error = error


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Provide the SQLAlchemy async session factory (overridable in tests)."""
    return async_session_factory


def get_query_service(
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
) -> ReviewQueryService:
    """Instantiate ReviewQueryService bound to the active session factory."""
    return ReviewQueryService(session_factory)


def get_sync_service(
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
) -> SyncService:
    """Instantiate SyncService bound to the active session factory."""
    return SyncService(session_factory)


def get_analytics_service(
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
) -> AnalyticsService:
    """Instantiate AnalyticsService bound to the active session factory."""
    return AnalyticsService(session_factory)


def get_task_store(request: Request) -> SyncTaskStore:
    """Return the application-scoped background sync task store."""
    store = getattr(request.app.state, "sync_task_store", None)
    if not isinstance(store, SyncTaskStore):
        store = SyncTaskStore()
        request.app.state.sync_task_store = store
    return store
