"""Concurrency guard preventing overlapping sync runs on the same location or Playwright profile."""

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from reviews_agg.db.models import ProviderType

BROWSER_PROVIDERS: frozenset[ProviderType] = frozenset(
    {ProviderType.GOOGLE, ProviderType.YANDEX}
)


@dataclass(frozen=True)
class ActiveSyncLock:
    """Metadata describing an active synchronization lock."""

    task_id: str
    started_at: datetime
    location_ids: tuple[UUID, ...] = ()
    browser_providers: tuple[ProviderType, ...] = ()


@dataclass(frozen=True)
class SyncLockLease:
    """Handle returned by `acquire()` and passed to `release()`."""

    lease_id: UUID = field(default_factory=uuid4)
    task_id: str = ""
    location_ids: tuple[UUID, ...] = ()
    browser_providers: tuple[ProviderType, ...] = ()


class SyncConflictError(Exception):
    """Raised when a requested sync conflicts with an already running synchronization."""

    def __init__(self, detail: str, *, active_task_id: str) -> None:
        self.detail = detail
        self.active_task_id = active_task_id
        super().__init__(detail)


class SyncConcurrencyGuard:
    """In-process guard protecting per-location syncs and persistent Playwright profiles."""

    def __init__(self) -> None:
        self._mutex = asyncio.Lock()
        self._active_locations: dict[UUID, ActiveSyncLock] = {}
        self._active_browser_providers: dict[ProviderType, ActiveSyncLock] = {}

    async def acquire(
        self,
        *,
        location_ids: Iterable[UUID] = (),
        providers: Iterable[ProviderType] | None = None,
        task_id: UUID | str | None = None,
    ) -> SyncLockLease:
        """Acquire exclusive locks for the given locations and any browser providers."""
        loc_tuple = tuple(dict.fromkeys(location_ids))
        prov_tuple = tuple(
            dict.fromkeys(p for p in (providers or ()) if p in BROWSER_PROVIDERS)
        )
        effective_task_id = str(task_id or uuid4())

        async with self._mutex:
            for loc_id in loc_tuple:
                existing = self._active_locations.get(loc_id)
                if existing is not None:
                    raise SyncConflictError(
                        f"Synchronization is already in progress for location {loc_id}.",
                        active_task_id=existing.task_id,
                    )

            for prov in prov_tuple:
                existing = self._active_browser_providers.get(prov)
                if existing is not None:
                    raise SyncConflictError(
                        (
                            f"Browser synchronization for provider '{prov.value}' is already "
                            "in progress (Playwright profile is locked)."
                        ),
                        active_task_id=existing.task_id,
                    )

            lock_entry = ActiveSyncLock(
                task_id=effective_task_id,
                started_at=datetime.now(UTC),
                location_ids=loc_tuple,
                browser_providers=prov_tuple,
            )
            for loc_id in loc_tuple:
                self._active_locations[loc_id] = lock_entry
            for prov in prov_tuple:
                self._active_browser_providers[prov] = lock_entry

        return SyncLockLease(
            task_id=effective_task_id,
            location_ids=loc_tuple,
            browser_providers=prov_tuple,
        )

    async def release(self, lease: SyncLockLease | None) -> None:
        """Release all location and browser provider locks associated with `lease`."""
        if lease is None:
            return
        async with self._mutex:
            for loc_id in lease.location_ids:
                current = self._active_locations.get(loc_id)
                if current is not None and current.task_id == lease.task_id:
                    self._active_locations.pop(loc_id, None)
            for prov in lease.browser_providers:
                current = self._active_browser_providers.get(prov)
                if current is not None and current.task_id == lease.task_id:
                    self._active_browser_providers.pop(prov, None)

    @asynccontextmanager
    async def guard(
        self,
        *,
        location_ids: Iterable[UUID] = (),
        providers: Iterable[ProviderType] | None = None,
        task_id: UUID | str | None = None,
    ) -> AsyncIterator[SyncLockLease]:
        """Async context manager that acquires locks and always releases them in finally."""
        lease = await self.acquire(
            location_ids=location_ids,
            providers=providers,
            task_id=task_id,
        )
        try:
            yield lease
        finally:
            await self.release(lease)
