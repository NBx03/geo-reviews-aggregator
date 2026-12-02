"""Synchronization trigger, concurrency guard, background task status, and sync run logs."""

from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status

from reviews_agg.api.dependencies import (
    SyncTaskStore,
    get_query_service,
    get_sync_guard,
    get_sync_service,
    get_task_store,
)
from reviews_agg.api.sync_guard import SyncConcurrencyGuard, SyncLockLease
from reviews_agg.db.models import ProviderType, SyncStatus
from reviews_agg.schemas.api import (
    MAX_PG_INT32,
    OrganizationBranchSyncResult,
    OrganizationSyncResponse,
    SyncLocationRequest,
    SyncOrganizationRequest,
    SyncRunItem,
    SyncRunListResponse,
    SyncTaskAcceptedResponse,
    SyncTaskStatusResponse,
)
from reviews_agg.schemas.domain import LocationSyncReport
from reviews_agg.services.query_service import ReviewQueryService
from reviews_agg.services.sync_service import SyncService

router = APIRouter(prefix="/api/v1", tags=["Sync"])


async def _run_location_sync_task(
    task_id: UUID,
    location_id: UUID,
    params: SyncLocationRequest,
    sync_service: SyncService,
    task_store: SyncTaskStore,
    sync_guard: SyncConcurrencyGuard,
    lease: SyncLockLease,
) -> None:
    task_store.mark_running(task_id)
    try:
        report = await sync_service.sync_location(
            location_id,
            providers=params.providers,
            mode=params.mode,
            max_reviews=params.max_reviews,
            time_budget_sec=params.time_budget_sec,
        )
        task_store.mark_completed(task_id, report)
    except Exception as exc:
        task_store.mark_failed(task_id, str(exc))
    finally:
        await sync_guard.release(lease)


async def _run_organization_sync_task(
    task_id: UUID,
    org_identifier: str,
    params: SyncOrganizationRequest,
    sync_service: SyncService,
    task_store: SyncTaskStore,
    sync_guard: SyncConcurrencyGuard,
    lease: SyncLockLease,
) -> None:
    task_store.mark_running(task_id)
    try:
        results = await sync_service.sync_organization(
            org_identifier,
            providers=params.providers,
            mode=params.mode,
            max_reviews=params.max_reviews,
            time_budget_sec=params.time_budget_sec,
            only_unsynced=params.only_unsynced,
        )
        payload = OrganizationSyncResponse(
            organization=org_identifier,
            branches_synced=len(results),
            results=[
                OrganizationBranchSyncResult(
                    location_id=loc.id,
                    location_name=loc.name,
                    report=report,
                )
                for loc, report in results
            ],
        )
        task_store.mark_completed(task_id, payload)
    except Exception as exc:
        task_store.mark_failed(task_id, str(exc))
    finally:
        await sync_guard.release(lease)


@router.post(
    "/locations/{location_id}/sync",
    response_model=LocationSyncReport | SyncTaskAcceptedResponse,
    summary="Synchronize a single location",
    description=(
        "Synchronize selected providers for a location synchronously (200 OK) or "
        "in FastAPI BackgroundTasks when background=true (202 Accepted). "
        "Returns 409 Conflict if the location or its Playwright browser profile is already syncing."
    ),
)
async def sync_location(
    location_id: UUID,
    body: SyncLocationRequest,
    background_tasks: BackgroundTasks,
    response: Response,
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    task_store: Annotated[SyncTaskStore, Depends(get_task_store)],
    sync_guard: Annotated[SyncConcurrencyGuard, Depends(get_sync_guard)],
) -> LocationSyncReport | SyncTaskAcceptedResponse:
    location = await query_service.ensure_location_exists(location_id)
    target_providers = (
        list(body.providers)
        if body.providers is not None
        else [src.provider for src in location.sources]
    )

    if body.background:
        planned_task_id = uuid4()
        lease = await sync_guard.acquire(
            location_ids=[location_id],
            providers=target_providers,
            task_id=planned_task_id,
        )
        try:
            task = task_store.create_task(
                task_type="location",
                target=str(location_id),
                task_id=planned_task_id,
            )
            background_tasks.add_task(
                _run_location_sync_task,
                task.task_id,
                location_id,
                body,
                sync_service,
                task_store,
                sync_guard,
                lease,
            )
        except Exception:
            await sync_guard.release(lease)
            raise
        response.status_code = status.HTTP_202_ACCEPTED
        return SyncTaskAcceptedResponse(
            task_id=task.task_id,
            status=task.status,
            task_type="location",
            target=str(location_id),
            status_url=f"/api/v1/sync-tasks/{task.task_id}",
        )

    async with sync_guard.guard(location_ids=[location_id], providers=target_providers):
        return await sync_service.sync_location(
            location_id,
            providers=body.providers,
            mode=body.mode,
            max_reviews=body.max_reviews,
            time_budget_sec=body.time_budget_sec,
        )


@router.post(
    "/organizations/{org_identifier}/sync",
    response_model=OrganizationSyncResponse | SyncTaskAcceptedResponse,
    summary="Batch-synchronize organization branches",
    description=(
        "Sequentially synchronize branches of an organization (with optional only_unsynced "
        "filter). Set background=true for 202 Accepted async execution. "
        "Returns 409 Conflict if any target location or Playwright profile is already locked."
    ),
)
async def sync_organization(
    org_identifier: str,
    body: SyncOrganizationRequest,
    background_tasks: BackgroundTasks,
    response: Response,
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    task_store: Annotated[SyncTaskStore, Depends(get_task_store)],
    sync_guard: Annotated[SyncConcurrencyGuard, Depends(get_sync_guard)],
) -> OrganizationSyncResponse | SyncTaskAcceptedResponse:
    canonical_org, loc_ids, attached_providers = await query_service.get_organization_sync_targets(
        org_identifier
    )
    target_providers = list(body.providers) if body.providers is not None else attached_providers

    if body.background:
        planned_task_id = uuid4()
        lease = await sync_guard.acquire(
            location_ids=loc_ids,
            providers=target_providers,
            task_id=planned_task_id,
        )
        try:
            task = task_store.create_task(
                task_type="organization",
                target=canonical_org,
                task_id=planned_task_id,
            )
            background_tasks.add_task(
                _run_organization_sync_task,
                task.task_id,
                org_identifier,
                body,
                sync_service,
                task_store,
                sync_guard,
                lease,
            )
        except Exception:
            await sync_guard.release(lease)
            raise
        response.status_code = status.HTTP_202_ACCEPTED
        return SyncTaskAcceptedResponse(
            task_id=task.task_id,
            status=task.status,
            task_type="organization",
            target=canonical_org,
            status_url=f"/api/v1/sync-tasks/{task.task_id}",
        )

    async with sync_guard.guard(location_ids=loc_ids, providers=target_providers):
        results = await sync_service.sync_organization(
            org_identifier,
            providers=body.providers,
            mode=body.mode,
            max_reviews=body.max_reviews,
            time_budget_sec=body.time_budget_sec,
            only_unsynced=body.only_unsynced,
        )
    return OrganizationSyncResponse(
        organization=canonical_org,
        branches_synced=len(results),
        results=[
            OrganizationBranchSyncResult(
                location_id=loc.id,
                location_name=loc.name,
                report=report,
            )
            for loc, report in results
        ],
    )


@router.get(
    "/sync-tasks/{task_id}",
    response_model=SyncTaskStatusResponse,
    summary="Get background sync task status",
    description="Poll the status and result of a background synchronization task.",
)
async def get_sync_task_status(
    task_id: UUID,
    task_store: Annotated[SyncTaskStore, Depends(get_task_store)],
) -> SyncTaskStatusResponse:
    task = task_store.get_task(task_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sync task {task_id} was not found.",
        )
    return task


@router.get(
    "/sync-runs",
    response_model=SyncRunListResponse,
    summary="List synchronization run logs",
    description="List persisted sync_runs filtered by location_id, provider, and status.",
)
async def list_sync_runs(
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    location_id: Annotated[UUID | None, Query(description="Filter by location UUID.")] = None,
    provider: Annotated[ProviderType | None, Query(description="Filter by provider.")] = None,
    sync_status: Annotated[
        SyncStatus | None, Query(alias="status", description="Filter by sync status.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="Page size.")] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_PG_INT32, description="Pagination offset.")] = 0,
) -> SyncRunListResponse:
    items, total = await query_service.list_sync_runs(
        location_id=location_id,
        provider=provider,
        status=sync_status,
        limit=limit,
        offset=offset,
    )
    return SyncRunListResponse(total=total, limit=limit, offset=offset, items=items)


@router.get(
    "/sync-runs/{run_id}",
    response_model=SyncRunItem,
    summary="Get synchronization run details",
    description="Return details for a specific sync_runs record.",
)
async def get_sync_run_detail(
    run_id: UUID,
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> SyncRunItem:
    return await query_service.get_sync_run_detail(run_id)
