"""Orchestration service for managing locations, syncing providers, and exporting data."""

import asyncio
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reviews_agg.config import settings
from reviews_agg.db.models import Location, LocationSource, ProviderType, SyncMode, SyncStatus
from reviews_agg.providers import (
    BaseReviewProvider,
    GoogleMapsProvider,
    InvalidUrlError,
    ProviderError,
    ResolvedLocationUrl,
    TwoGisProvider,
    YandexMapsProvider,
    resolve_url,
)
from reviews_agg.repositories import (
    bulk_upsert_reviews,
    count_text_reviews,
    create_location,
    create_source_snapshot,
    create_sync_run,
    get_latest_review_timestamp,
    get_location_with_sources,
    get_or_create_organization,
    get_organization_with_locations,
    list_reviews,
    mark_missing_reviews_deleted,
    update_location_aggregates,
    upsert_location_source,
)
from reviews_agg.schemas.domain import (
    BranchCandidate,
    GeoWarning,
    LocationSyncReport,
    NormalizedSummary,
    SourceSyncReport,
)
from reviews_agg.services.geo import check_geo_mismatch
from reviews_agg.services.rating import calculate_weighted_rating


class _ExportOrganization(BaseModel):
    id: UUID
    name: str


class _ExportLocation(BaseModel):
    id: UUID
    name: str
    address: str | None
    weighted_rating: Decimal | None
    total_ratings_count: int
    total_reviews_count: int
    validation_warnings: list[Any]
    created_at: datetime
    updated_at: datetime


class _ExportSource(BaseModel):
    id: UUID
    provider: ProviderType
    raw_url: str
    canonical_url: str | None
    external_place_id: str | None
    parsed_address: str | None
    latitude: float | None
    longitude: float | None
    rating: Decimal | None
    ratings_count: int | None
    reviews_count: int | None
    rating_breakdown: dict[str, int]
    source_metadata: dict[str, Any]
    last_sync_status: SyncStatus | None
    last_synced_at: datetime | None
    last_error: str | None


class _ExportReviewItem(BaseModel):
    id: UUID
    provider: ProviderType
    external_review_id: str
    rating: int
    text: str | None
    published_at: datetime | None
    edited_at: datetime | None
    author_name: str | None
    author_avatar_url: str | None
    author_meta: dict[str, Any]
    photos: list[Any]
    official_reply: dict[str, Any] | None
    fetched_at: datetime
    updated_at: datetime


class _ExportReviewsPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[_ExportReviewItem]


class _ExportPayload(BaseModel):
    organization: _ExportOrganization
    location: _ExportLocation
    sources: list[_ExportSource]
    reviews: _ExportReviewsPage


class SyncService:
    """Service layer coordinating URL registration, provider sync, and data export."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        providers: Mapping[ProviderType, BaseReviewProvider] | None = None,
        geo_threshold_meters: float | None = None,
        delta_lookback_days: int = 3,
    ) -> None:
        self.session_factory = session_factory
        self.providers: dict[ProviderType, BaseReviewProvider] = (
            dict(providers)
            if providers is not None
            else {
                ProviderType.TWOGIS: TwoGisProvider(),
                ProviderType.GOOGLE: GoogleMapsProvider(),
                ProviderType.YANDEX: YandexMapsProvider(),
            }
        )
        self.geo_threshold_meters = (
            geo_threshold_meters
            if geo_threshold_meters is not None
            else settings.GEO_MISMATCH_THRESHOLD_METERS
        )
        self.delta_lookback_days = delta_lookback_days
        self._source_locks: dict[UUID, asyncio.Lock] = {}

    async def add_location_with_urls(
        self,
        org_name: str,
        location_name: str,
        urls: Sequence[str],
        address: str | None = None,
    ) -> tuple[Location, list[LocationSource]]:
        """Resolve provider URLs concurrently and persist organization, location, and sources."""
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=settings.DEFAULT_REQUEST_TIMEOUT_SEC,
        ) as client:
            resolved_urls = await asyncio.gather(*(resolve_url(url, client=client) for url in urls))

        async with self.session_factory() as session:
            async with session.begin():
                org = await get_or_create_organization(session, org_name)
                location = await create_location(
                    session,
                    org.id,
                    location_name,
                    address=address,
                )
                sources = [
                    await upsert_location_source(session, location.id, resolved)
                    for resolved in resolved_urls
                ]
                coords_by_provider = {
                    src.provider: (src.latitude, src.longitude)
                    for src in sources
                    if src.latitude is not None and src.longitude is not None
                }
                warnings = check_geo_mismatch(coords_by_provider, self.geo_threshold_meters)
                if warnings:
                    location.validation_warnings = [w.model_dump(mode="json") for w in warnings]
                    await session.flush()

        return location, sources

    async def add_source_to_location(
        self,
        location_id: UUID,
        url: str,
    ) -> tuple[LocationSource, list[GeoWarning]]:
        """Resolve a map URL, attach or update the source, and refresh geo warnings."""
        async with self.session_factory() as session:
            existing = await get_location_with_sources(session, location_id)
            if existing is None:
                raise ValueError(f"Location {location_id} was not found.")

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=settings.DEFAULT_REQUEST_TIMEOUT_SEC,
        ) as client:
            resolved = await resolve_url(url, client=client)

        async with self.session_factory() as session:
            async with session.begin():
                source = await upsert_location_source(session, location_id, resolved)
                all_sources = list(
                    (
                        await session.execute(
                            select(LocationSource).where(LocationSource.location_id == location_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                coords_by_provider = {
                    src.provider: (src.latitude, src.longitude)
                    for src in all_sources
                    if src.latitude is not None and src.longitude is not None
                }
                warnings = check_geo_mismatch(coords_by_provider, self.geo_threshold_meters)
                await session.execute(
                    update(Location)
                    .where(Location.id == location_id)
                    .values(
                        validation_warnings=[w.model_dump(mode="json") for w in warnings],
                    )
                )

        return source, warnings

    async def sync_organization(
        self,
        org_identifier: str,
        *,
        providers: Sequence[ProviderType] | None = None,
        mode: SyncMode = SyncMode.DELTA,
        max_reviews: int | None = None,
        time_budget_sec: float | None = None,
        only_unsynced: bool = False,
    ) -> list[tuple[Location, LocationSyncReport]]:
        """Sequentially sync all (or only unsynced) branches of an organization."""
        async with self.session_factory() as session:
            org = await get_organization_with_locations(session, org_identifier)
            if org is None:
                raise ValueError(f"Organization '{org_identifier}' was not found.")

            selected_providers = set(providers) if providers else None
            target_locations: list[Location] = []
            for loc in sorted(org.locations, key=lambda item: item.name):
                relevant_sources = [
                    src
                    for src in loc.sources
                    if selected_providers is None or src.provider in selected_providers
                ]
                if not relevant_sources:
                    continue
                if only_unsynced and not any(
                    src.last_synced_at is None for src in relevant_sources
                ):
                    continue
                target_locations.append(loc)

        results: list[tuple[Location, LocationSyncReport]] = []
        for loc in target_locations:
            report = await self.sync_location(
                loc.id,
                providers=providers,
                mode=mode,
                max_reviews=max_reviews,
                time_budget_sec=time_budget_sec,
            )
            results.append((loc, report))
        return results

    async def sync_location(
        self,
        location_id: UUID,
        *,
        providers: Sequence[ProviderType] | None = None,
        mode: SyncMode = SyncMode.DELTA,
        max_reviews: int | None = None,
        time_budget_sec: float | None = None,
    ) -> LocationSyncReport:
        """Synchronize all selected sources for a location and recompute aggregates."""
        async with self.session_factory() as session:
            location = await get_location_with_sources(session, location_id)
            if location is None:
                raise ValueError(f"Location {location_id} was not found.")

            selected_providers = set(providers) if providers else None
            selected_sources = [
                source
                for source in location.sources
                if selected_providers is None or source.provider in selected_providers
            ]

        source_reports = list(
            await asyncio.gather(
                *(
                    self._sync_single_source(
                        source,
                        mode=mode,
                        max_reviews=max_reviews,
                        time_budget_sec=time_budget_sec,
                    )
                    for source in selected_sources
                ),
                return_exceptions=False,
            )
        )

        weighted_rating: Decimal | None = None
        total_ratings_count = 0
        total_reviews_count = 0
        warnings: list[GeoWarning] = []

        async with self.session_factory() as session:
            async with session.begin():
                refreshed = await get_location_with_sources(session, location_id)
                if refreshed is None:
                    raise ValueError(f"Location {location_id} was not found.")

                all_sources = refreshed.sources
                weighted_rating, total_ratings_count = calculate_weighted_rating(
                    [(src.rating, src.ratings_count) for src in all_sources]
                )
                total_reviews_count = sum(
                    src.reviews_count for src in all_sources if src.reviews_count is not None
                )
                coords_by_provider = {
                    src.provider: (src.latitude, src.longitude)
                    for src in all_sources
                    if src.latitude is not None and src.longitude is not None
                }
                warnings = check_geo_mismatch(coords_by_provider, self.geo_threshold_meters)
                if not refreshed.address:
                    for src in sorted(all_sources, key=lambda s: s.provider.value):
                        if src.parsed_address:
                            refreshed.address = src.parsed_address
                            break
                await update_location_aggregates(
                    session,
                    location_id,
                    weighted_rating,
                    total_ratings_count,
                    total_reviews_count,
                    [warning.model_dump(mode="json") for warning in warnings],
                )

        if not source_reports or all(r.status == SyncStatus.SUCCESS for r in source_reports):
            overall_status = SyncStatus.SUCCESS
        elif all(r.status == SyncStatus.FAILED for r in source_reports):
            overall_status = SyncStatus.FAILED
        else:
            overall_status = SyncStatus.PARTIAL

        return LocationSyncReport(
            location_id=location_id,
            overall_status=overall_status,
            weighted_rating=weighted_rating,
            total_ratings_count=total_ratings_count,
            total_reviews_count=total_reviews_count,
            warnings=warnings,
            sources=source_reports,
        )

    async def _sync_single_source(
        self,
        source: LocationSource,
        *,
        mode: SyncMode,
        max_reviews: int | None,
        time_budget_sec: float | None,
    ) -> SourceSyncReport:
        lock = self._source_locks.setdefault(source.id, asyncio.Lock())
        if lock.locked():
            return SourceSyncReport(
                provider=source.provider,
                status=SyncStatus.FAILED,
                error_code="SYNC_IN_PROGRESS",
                error_message="Synchronization is already in progress for this source.",
            )

        async with lock:
            started_at = datetime.now(UTC)
            t0 = time.perf_counter()

            provider_impl = self.providers.get(source.provider)
            if provider_impl is None:
                duration_ms = int((time.perf_counter() - t0) * 1000)
                error_message = f"No provider registered for {source.provider.value}."
                await self._record_source_outcome(
                    source_id=source.id,
                    mode=mode,
                    status=SyncStatus.FAILED,
                    error_code="PROVIDER_NOT_FOUND",
                    error_message=error_message,
                    stop_reason="error",
                    duration_ms=duration_ms,
                    started_at=started_at,
                )
                return SourceSyncReport(
                    provider=source.provider,
                    status=SyncStatus.FAILED,
                    duration_ms=duration_ms,
                    stop_reason="error",
                    error_code="PROVIDER_NOT_FOUND",
                    error_message=error_message,
                )

            if provider_impl.supports_streaming:
                return await self._sync_streaming_source(
                    source,
                    provider_impl,
                    mode=mode,
                    max_reviews=max_reviews,
                    time_budget_sec=time_budget_sec,
                    started_at=started_at,
                    t0=t0,
                )
            return await self._sync_batch_source(
                source,
                provider_impl,
                mode=mode,
                max_reviews=max_reviews,
                started_at=started_at,
                t0=t0,
            )

    def _apply_summary_to_source(
        self,
        db_source: LocationSource,
        summary: NormalizedSummary,
    ) -> None:
        db_source.rating = summary.rating
        db_source.ratings_count = summary.ratings_count
        if summary.reviews_count is not None:
            db_source.reviews_count = summary.reviews_count
        db_source.rating_breakdown = dict(summary.rating_breakdown)
        db_source.source_metadata = summary.metadata.model_dump(mode="json")
        if summary.canonical_url is not None:
            db_source.canonical_url = summary.canonical_url
        if summary.parsed_address is not None:
            db_source.parsed_address = summary.parsed_address
        if summary.latitude is not None:
            db_source.latitude = summary.latitude
        if summary.longitude is not None:
            db_source.longitude = summary.longitude

    async def _sync_streaming_source(
        self,
        source: LocationSource,
        provider_impl: BaseReviewProvider,
        *,
        mode: SyncMode,
        max_reviews: int | None,
        time_budget_sec: float | None,
        started_at: datetime,
        t0: float,
    ) -> SourceSyncReport:
        if mode == SyncMode.FULL:
            start_offset = 0
            start_cursor: str | None = None
            effective_since_dt: datetime | None = None
            is_backfill_run = True
        elif source.backfill_completed:
            start_offset = 0
            start_cursor = None
            is_backfill_run = False
            async with self.session_factory() as read_session:
                latest_ts = await get_latest_review_timestamp(read_session, source.id)
            effective_since_dt = (
                latest_ts - timedelta(days=self.delta_lookback_days)
                if latest_ts is not None
                else None
            )
        else:
            start_offset = source.backfill_offset
            start_cursor = source.backfill_cursor
            effective_since_dt = None
            is_backfill_run = True

        total_fetched = 0
        total_inserted = 0
        total_updated = 0
        pages_processed = 0
        seen_external_ids: set[str] = set()
        latest_summary: NormalizedSummary | None = None
        last_has_more = False
        last_next_offset = start_offset
        last_next_cursor: str | None = start_cursor
        reached_since_cutoff = False
        timed_out_budget = False
        limited_view_hit = False
        source_capped_hit = False
        source_cap_reason: str | None = None

        try:
            async for page in provider_impl.iter_pages(
                source.external_place_id or "",
                source.canonical_url or source.raw_url,
                start_offset=start_offset,
                start_cursor=start_cursor,
                since_dt=effective_since_dt,
                max_reviews=max_reviews,
            ):
                async with self.session_factory() as session:
                    async with session.begin():
                        inserted, updated = await bulk_upsert_reviews(
                            session,
                            source.id,
                            page.reviews,
                        )
                        db_source = await session.get(LocationSource, source.id)
                        if db_source is None:
                            raise ValueError(f"LocationSource {source.id} was not found.")

                        if page.summary is not None:
                            latest_summary = page.summary
                            self._apply_summary_to_source(db_source, page.summary)

                        if is_backfill_run and page.has_more:
                            db_source.backfill_offset = page.next_offset
                            db_source.backfill_cursor = page.next_cursor
                            db_source.backfill_completed = False

                total_fetched += len(page.reviews)
                total_inserted += inserted
                total_updated += updated
                pages_processed += 1
                seen_external_ids.update(rev.external_review_id for rev in page.reviews)
                last_has_more = page.has_more
                last_next_offset = page.next_offset
                last_next_cursor = page.next_cursor
                reached_since_cutoff = reached_since_cutoff or page.reached_since_cutoff
                limited_view_hit = limited_view_hit or page.limited_view
                if page.source_capped:
                    source_capped_hit = True
                    if page.source_cap_reason:
                        source_cap_reason = page.source_cap_reason

                if (
                    time_budget_sec is not None
                    and (time.perf_counter() - t0) >= time_budget_sec
                    and page.has_more
                ):
                    timed_out_budget = True
                    break

            error_code: str | None = None
            error_message: str | None = None

            if limited_view_hit:
                status = SyncStatus.PARTIAL
                stop_reason = "limited_view_sign_in_required"
                error_code = "LIMITED_VIEW"
                error_message = (
                    "Google Maps Limited View active: sign in via 'reviews-agg auth google' "
                    "for full review history"
                )
                final_backfill_completed = False
                final_backfill_offset = source.backfill_offset
                final_backfill_cursor = source.backfill_cursor
            elif source_capped_hit:
                status = SyncStatus.PARTIAL
                stop_reason = source_cap_reason or "yandex_offset_limit_600"
                error_code = "SOURCE_OFFSET_LIMIT"
                error_message = (
                    "Yandex Maps caps pagination at 600 reviews per ranking; "
                    "newer reviews synced and soft-delete skipped"
                )
                final_backfill_completed = True
                final_backfill_offset = 0
                final_backfill_cursor = None
            elif timed_out_budget:
                status = SyncStatus.PARTIAL
                stop_reason = "time_budget_exceeded"
                final_backfill_completed = False
                final_backfill_offset = last_next_offset
                final_backfill_cursor = last_next_cursor
            elif reached_since_cutoff:
                status = SyncStatus.SUCCESS
                stop_reason = "delta_cutoff"
                final_backfill_completed = source.backfill_completed
                final_backfill_offset = source.backfill_offset
                final_backfill_cursor = source.backfill_cursor
            elif (
                max_reviews is not None
                and last_has_more
                and total_fetched >= max_reviews
            ):
                status = SyncStatus.SUCCESS
                stop_reason = "max_reviews"
                if is_backfill_run:
                    final_backfill_completed = False
                    final_backfill_offset = last_next_offset
                    final_backfill_cursor = last_next_cursor
                else:
                    final_backfill_completed = source.backfill_completed
                    final_backfill_offset = source.backfill_offset
                    final_backfill_cursor = source.backfill_cursor
            elif last_has_more:
                status = SyncStatus.PARTIAL
                stop_reason = "incomplete_pagination"
                final_backfill_completed = False
                final_backfill_offset = last_next_offset
                final_backfill_cursor = last_next_cursor
            else:
                status = SyncStatus.SUCCESS
                stop_reason = "completed"
                final_backfill_completed = True
                final_backfill_offset = 0
                final_backfill_cursor = None

            deleted_count = 0
            duration_ms = int((time.perf_counter() - t0) * 1000)

            async with self.session_factory() as session:
                async with session.begin():
                    db_source = await session.get(LocationSource, source.id)
                    if db_source is None:
                        raise ValueError(f"LocationSource {source.id} was not found.")

                    if (
                        mode == SyncMode.FULL
                        and stop_reason == "completed"
                        and not limited_view_hit
                        and not source_capped_hit
                    ):
                        deleted_count = await mark_missing_reviews_deleted(
                            session,
                            source.id,
                            seen_external_ids,
                        )

                    if db_source.reviews_count is None or (
                        latest_summary is not None and latest_summary.reviews_count is None
                    ):
                        db_source.reviews_count = await count_text_reviews(session, source.id)

                    db_source.backfill_completed = final_backfill_completed
                    db_source.backfill_offset = final_backfill_offset
                    db_source.backfill_cursor = final_backfill_cursor
                    db_source.last_sync_status = status
                    db_source.last_synced_at = datetime.now(UTC)
                    db_source.last_error = error_message

                    sync_run = await create_sync_run(
                        session,
                        location_source_id=source.id,
                        mode=mode,
                        status=status,
                        fetched_count=total_fetched,
                        inserted_count=total_inserted,
                        updated_count=total_updated,
                        deleted_count=deleted_count,
                        pages_processed=pages_processed,
                        stop_reason=stop_reason,
                        error_code=error_code,
                        error_message=error_message,
                        duration_ms=duration_ms,
                        started_at=started_at,
                        finished_at=datetime.now(UTC),
                    )
                    if latest_summary is not None:
                        meta = db_source.source_metadata or {}
                        await create_source_snapshot(
                            session,
                            location_source_id=source.id,
                            sync_run_id=sync_run.id,
                            rating=db_source.rating,
                            ratings_count=db_source.ratings_count,
                            reviews_count=db_source.reviews_count,
                            rating_breakdown=db_source.rating_breakdown,
                            average_check_rub=meta.get("average_check_rub"),
                            facts_count=len(meta.get("facts") or []),
                        )

                    final_rating = db_source.rating
                    final_ratings_count = db_source.ratings_count
                    final_reviews_count = db_source.reviews_count

            return SourceSyncReport(
                provider=source.provider,
                status=status,
                rating=final_rating,
                ratings_count=final_ratings_count,
                reviews_count=final_reviews_count,
                fetched=total_fetched,
                inserted=total_inserted,
                updated=total_updated,
                deleted=deleted_count,
                pages_processed=pages_processed,
                backfill_completed=final_backfill_completed,
                backfill_offset=final_backfill_offset,
                stop_reason=stop_reason,
                duration_ms=duration_ms,
                error_code=error_code,
                error_message=error_message,
            )

        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error_code = exc.code if isinstance(exc, ProviderError) else "UNEXPECTED_ERROR"
            error_message = exc.message if isinstance(exc, ProviderError) else str(exc)
            err_status = SyncStatus.PARTIAL if pages_processed > 0 else SyncStatus.FAILED
            err_offset = last_next_offset if pages_processed > 0 else source.backfill_offset
            err_completed = False if is_backfill_run else source.backfill_completed

            await self._record_source_outcome(
                source_id=source.id,
                mode=mode,
                status=err_status,
                fetched_count=total_fetched,
                inserted_count=total_inserted,
                updated_count=total_updated,
                pages_processed=pages_processed,
                stop_reason="error",
                error_code=error_code,
                error_message=error_message,
                duration_ms=duration_ms,
                started_at=started_at,
                record_snapshot=pages_processed > 0 and latest_summary is not None,
            )
            return SourceSyncReport(
                provider=source.provider,
                status=err_status,
                rating=latest_summary.rating if latest_summary is not None else None,
                ratings_count=latest_summary.ratings_count if latest_summary is not None else None,
                reviews_count=latest_summary.reviews_count if latest_summary is not None else None,
                fetched=total_fetched,
                inserted=total_inserted,
                updated=total_updated,
                deleted=0,
                pages_processed=pages_processed,
                backfill_completed=err_completed,
                backfill_offset=err_offset,
                stop_reason="error",
                duration_ms=duration_ms,
                error_code=error_code,
                error_message=error_message,
            )

    async def _sync_batch_source(
        self,
        source: LocationSource,
        provider_impl: BaseReviewProvider,
        *,
        mode: SyncMode,
        max_reviews: int | None,
        started_at: datetime,
        t0: float,
    ) -> SourceSyncReport:
        try:
            since_dt: datetime | None = None
            if mode == SyncMode.DELTA:
                async with self.session_factory() as read_session:
                    latest_ts = await get_latest_review_timestamp(read_session, source.id)
                if latest_ts is not None:
                    since_dt = latest_ts - timedelta(days=self.delta_lookback_days)

            fetch_result = await provider_impl.fetch(
                source.external_place_id or "",
                source.canonical_url or source.raw_url,
                since_dt=since_dt,
                max_reviews=max_reviews,
            )

            deleted_count = 0
            async with self.session_factory() as session:
                async with session.begin():
                    inserted, updated = await bulk_upsert_reviews(
                        session,
                        source.id,
                        fetch_result.reviews,
                    )
                    if mode == SyncMode.FULL:
                        deleted_count = await mark_missing_reviews_deleted(
                            session,
                            source.id,
                            {rev.external_review_id for rev in fetch_result.reviews},
                        )

                    summary = fetch_result.summary
                    resolved_reviews_count = (
                        summary.reviews_count
                        if summary.reviews_count is not None
                        else await count_text_reviews(session, source.id)
                    )

                    db_source = await session.get(LocationSource, source.id)
                    if db_source is None:
                        raise ValueError(f"LocationSource {source.id} was not found.")

                    self._apply_summary_to_source(db_source, summary)
                    db_source.reviews_count = resolved_reviews_count
                    db_source.backfill_completed = True
                    db_source.backfill_offset = 0
                    db_source.backfill_cursor = None
                    db_source.last_sync_status = SyncStatus.SUCCESS
                    db_source.last_synced_at = datetime.now(UTC)
                    db_source.last_error = None

                    duration_ms = int((time.perf_counter() - t0) * 1000)
                    sync_run = await create_sync_run(
                        session,
                        location_source_id=source.id,
                        mode=mode,
                        status=SyncStatus.SUCCESS,
                        fetched_count=len(fetch_result.reviews),
                        inserted_count=inserted,
                        updated_count=updated,
                        deleted_count=deleted_count,
                        pages_processed=1,
                        stop_reason="completed",
                        duration_ms=duration_ms,
                        started_at=started_at,
                        finished_at=datetime.now(UTC),
                    )
                    meta = db_source.source_metadata or {}
                    await create_source_snapshot(
                        session,
                        location_source_id=source.id,
                        sync_run_id=sync_run.id,
                        rating=db_source.rating,
                        ratings_count=db_source.ratings_count,
                        reviews_count=db_source.reviews_count,
                        rating_breakdown=db_source.rating_breakdown,
                        average_check_rub=meta.get("average_check_rub"),
                        facts_count=len(meta.get("facts") or []),
                    )

            return SourceSyncReport(
                provider=source.provider,
                status=SyncStatus.SUCCESS,
                rating=summary.rating,
                ratings_count=summary.ratings_count,
                reviews_count=resolved_reviews_count,
                fetched=len(fetch_result.reviews),
                inserted=inserted,
                updated=updated,
                deleted=deleted_count,
                pages_processed=1,
                backfill_completed=True,
                backfill_offset=0,
                stop_reason="completed",
                duration_ms=duration_ms,
            )

        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error_code = exc.code if isinstance(exc, ProviderError) else "UNEXPECTED_ERROR"
            error_message = exc.message if isinstance(exc, ProviderError) else str(exc)
            await self._record_source_outcome(
                source_id=source.id,
                mode=mode,
                status=SyncStatus.FAILED,
                stop_reason="error",
                error_code=error_code,
                error_message=error_message,
                duration_ms=duration_ms,
                started_at=started_at,
            )
            return SourceSyncReport(
                provider=source.provider,
                status=SyncStatus.FAILED,
                duration_ms=duration_ms,
                stop_reason="error",
                error_code=error_code,
                error_message=error_message,
            )

    async def _record_source_outcome(
        self,
        *,
        source_id: UUID,
        mode: SyncMode,
        status: SyncStatus,
        error_code: str,
        error_message: str,
        stop_reason: str,
        duration_ms: int,
        started_at: datetime,
        fetched_count: int = 0,
        inserted_count: int = 0,
        updated_count: int = 0,
        pages_processed: int = 0,
        record_snapshot: bool = False,
    ) -> None:
        async with self.session_factory() as err_session:
            async with err_session.begin():
                db_source = await err_session.get(LocationSource, source_id)
                if db_source is not None:
                    db_source.last_sync_status = status
                    db_source.last_error = error_message

                sync_run = await create_sync_run(
                    err_session,
                    location_source_id=source_id,
                    mode=mode,
                    status=status,
                    fetched_count=fetched_count,
                    inserted_count=inserted_count,
                    updated_count=updated_count,
                    pages_processed=pages_processed,
                    stop_reason=stop_reason,
                    error_code=error_code,
                    error_message=error_message,
                    duration_ms=duration_ms,
                    started_at=started_at,
                    finished_at=datetime.now(UTC),
                )
                if record_snapshot and db_source is not None:
                    meta = db_source.source_metadata or {}
                    await create_source_snapshot(
                        err_session,
                        location_source_id=source_id,
                        sync_run_id=sync_run.id,
                        rating=db_source.rating,
                        ratings_count=db_source.ratings_count,
                        reviews_count=db_source.reviews_count,
                        rating_breakdown=db_source.rating_breakdown,
                        average_check_rub=meta.get("average_check_rub"),
                        facts_count=len(meta.get("facts") or []),
                    )

    async def export_location_payload(
        self,
        location_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Build a JSON-serializable export dictionary for a location and its reviews."""
        async with self.session_factory() as session:
            location = await get_location_with_sources(session, location_id)
            if location is None:
                raise ValueError(f"Location {location_id} was not found.")

            review_rows, total_count = await list_reviews(
                session,
                location_id,
                limit=limit,
                offset=offset,
            )

        payload = _ExportPayload(
            organization=_ExportOrganization(
                id=location.organization.id,
                name=location.organization.name,
            ),
            location=_ExportLocation(
                id=location.id,
                name=location.name,
                address=location.address,
                weighted_rating=location.weighted_rating,
                total_ratings_count=location.total_ratings_count,
                total_reviews_count=location.total_reviews_count,
                validation_warnings=list(location.validation_warnings),
                created_at=location.created_at,
                updated_at=location.updated_at,
            ),
            sources=[
                _ExportSource(
                    id=src.id,
                    provider=src.provider,
                    raw_url=src.raw_url,
                    canonical_url=src.canonical_url,
                    external_place_id=src.external_place_id,
                    parsed_address=src.parsed_address,
                    latitude=src.latitude,
                    longitude=src.longitude,
                    rating=src.rating,
                    ratings_count=src.ratings_count,
                    reviews_count=src.reviews_count,
                    rating_breakdown=dict(src.rating_breakdown),
                    source_metadata=dict(src.source_metadata),
                    last_sync_status=src.last_sync_status,
                    last_synced_at=src.last_synced_at,
                    last_error=src.last_error,
                )
                for src in sorted(location.sources, key=lambda s: s.provider.value)
            ],
            reviews=_ExportReviewsPage(
                total=total_count,
                limit=limit,
                offset=offset,
                items=[
                    _ExportReviewItem(
                        id=rev.id,
                        provider=provider,
                        external_review_id=rev.external_review_id,
                        rating=rev.rating,
                        text=rev.text,
                        published_at=rev.published_at,
                        edited_at=rev.edited_at,
                        author_name=rev.author_name,
                        author_avatar_url=rev.author_avatar_url,
                        author_meta=dict(rev.author_meta),
                        photos=list(rev.photos),
                        official_reply=(
                            dict(rev.official_reply) if rev.official_reply is not None else None
                        ),
                        fetched_at=rev.fetched_at,
                        updated_at=rev.updated_at,
                    )
                    for rev, provider in review_rows
                ],
            ),
        )
        return payload.model_dump(mode="json")

    async def discover_branches(
        self,
        url_or_location_id: str,
        *,
        add_missing: bool = False,
        limit: int = 50,
    ) -> tuple[str | None, list[BranchCandidate], list[Location]]:
        """Discover sibling 2GIS branches and optionally persist missing ones."""
        org_name: str | None = None
        existing_org_id: UUID | None = None
        external_place_id: str | None = None

        try:
            location_uuid = UUID(url_or_location_id)
        except ValueError:
            location_uuid = None

        if location_uuid is not None:
            async with self.session_factory() as session:
                location = await get_location_with_sources(session, location_uuid)
                if location is None:
                    raise ValueError(f"Location {location_uuid} was not found.")
                twogis_source = next(
                    (s for s in location.sources if s.provider == ProviderType.TWOGIS),
                    None,
                )
                if twogis_source is None or not twogis_source.external_place_id:
                    raise ValueError(f"Location {location_uuid} does not have a 2GIS source.")
                external_place_id = twogis_source.external_place_id
                org_name = location.organization.name
                existing_org_id = location.organization_id
        else:
            resolved = await resolve_url(url_or_location_id)
            if resolved.provider != ProviderType.TWOGIS:
                raise InvalidUrlError("Branch discovery currently supports only 2GIS URLs.")
            external_place_id = resolved.external_place_id

        provider_impl = self.providers.get(ProviderType.TWOGIS)
        if not isinstance(provider_impl, TwoGisProvider):
            raise ValueError("2GIS provider is not configured for branch discovery.")

        candidates = await provider_impl.discover_branches(external_place_id, limit=limit)
        if org_name is None and candidates:
            org_name = candidates[0].name.split(",", 1)[0].strip() or None

        created_locations: list[Location] = []
        if add_missing and candidates:
            candidate_ids = [c.external_place_id for c in candidates]
            async with self.session_factory() as session:
                async with session.begin():
                    if existing_org_id is None:
                        fallback_org = org_name or (
                            f"2GIS Org {candidates[0].external_org_id or external_place_id}"
                        )
                        org = await get_or_create_organization(session, fallback_org)
                        target_org_id = org.id
                        org_name = org.name
                    else:
                        target_org_id = existing_org_id

                    existing_stmt = select(LocationSource.external_place_id).where(
                        LocationSource.provider == ProviderType.TWOGIS,
                        LocationSource.external_place_id.in_(candidate_ids),
                    )
                    existing_ids = set((await session.execute(existing_stmt)).scalars().all())

                    for candidate in candidates:
                        if candidate.external_place_id in existing_ids:
                            continue
                        branch_name = (
                            f"{candidate.name} ({candidate.address})"
                            if candidate.address and candidate.address not in candidate.name
                            else candidate.name
                        )
                        loc = await create_location(
                            session,
                            target_org_id,
                            branch_name,
                            address=candidate.address,
                        )
                        src = await upsert_location_source(
                            session,
                            loc.id,
                            ResolvedLocationUrl(
                                provider=ProviderType.TWOGIS,
                                raw_url=candidate.canonical_url,
                                canonical_url=candidate.canonical_url,
                                external_place_id=candidate.external_place_id,
                                latitude=candidate.latitude,
                                longitude=candidate.longitude,
                            ),
                        )
                        if candidate.address is not None:
                            src.parsed_address = candidate.address
                        if candidate.rating is not None:
                            src.rating = candidate.rating
                        if candidate.reviews_count is not None:
                            src.reviews_count = candidate.reviews_count
                        existing_ids.add(candidate.external_place_id)
                        created_locations.append(loc)

        return org_name, candidates, created_locations
