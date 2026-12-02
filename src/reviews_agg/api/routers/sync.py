"""Synchronization trigger, background task status, and sync run audit endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status

from reviews_agg.api.dependencies import (
    SyncTaskStore,
    get_query_service,
    get_sync_service,
    get_task_store,
)
from reviews_agg.db.models import ProviderType, SyncStatus
from reviews_agg.schemas.api import (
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


async def _run_organization_sync_task(
    task_id: UUID,
    org_identifier: str,
    params: SyncOrganizationRequest,
    sync_service: SyncService,
    task_store: SyncTaskStore,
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


@router.post(
    "/locations/{location_id}/sync",
    response_model=LocationSyncReport | SyncTaskAcceptedResponse,
    summary="Synchronize a single location",
    description=(
        "Synchronize selected providers for a location synchronously (200 OK) or "
        "in FastAPI BackgroundTasks when background=true (202 Accepted)."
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
) -> LocationSyncReport | SyncTaskAcceptedResponse:
    await query_service.ensure_location_exists(location_id)

    if body.background:
        task = task_store.create_task(task_type="location", target=str(location_id))
        background_tasks.add_task(
            _run_location_sync_task,
            task.task_id,
            location_id,
            body,
            sync_service,
            task_store,
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return SyncTaskAcceptedResponse(
            task_id=task.task_id,
            status=task.status,
            task_type="location",
            target=str(location_id),
            status_url=f"/api/v1/sync-tasks/{task.task_id}",
        )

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
        "filter). Set background=true for 202 Accepted async execution."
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
) -> OrganizationSyncResponse | SyncTaskAcceptedResponse:
    canonical_org = await query_service.ensure_organization_exists(org_identifier)

    if body.background:
        task = task_store.create_task(task_type="organization", target=canonical_org)
        background_tasks.add_task(
            _run_organization_sync_task,
            task.task_id,
            org_identifier,
            body,
            sync_service,
            task_store,
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return SyncTaskAcceptedResponse(
            task_id=task.task_id,
            status=task.status,
            task_type="organization",
            target=canonical_org,
            status_url=f"/api/v1/sync-tasks/{task.task_id}",
        )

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
    offset: Annotated[int, Query(ge=0, description="Pagination offset.")] = 0,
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
