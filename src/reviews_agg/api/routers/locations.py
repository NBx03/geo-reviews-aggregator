"""Organizations, branch discovery, and location management endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from reviews_agg.api.dependencies import (
    get_analytics_service,
    get_query_service,
    get_sync_service,
)
from reviews_agg.schemas.api import (
    DiscoverBranchesRequest,
    DiscoverBranchesResponse,
    LocationCreateRequest,
    LocationListResponse,
    LocationResponse,
    LocationSourceAttachResponse,
    LocationSourceCreateRequest,
    OrganizationListResponse,
)
from reviews_agg.schemas.domain import GeoWarning, OrganizationSummary
from reviews_agg.services.analytics_service import AnalyticsService
from reviews_agg.services.query_service import ReviewQueryService, _map_source_summary
from reviews_agg.services.sync_service import SyncService

router = APIRouter(prefix="/api/v1", tags=["Organizations & Locations"])


@router.get(
    "/organizations",
    response_model=OrganizationListResponse,
    summary="List organizations",
    description="Return all organizations with branch counts.",
)
async def list_organizations(
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> OrganizationListResponse:
    items = await query_service.list_organizations()
    return OrganizationListResponse(total=len(items), items=items)


@router.get(
    "/organizations/{org_identifier}/summary",
    response_model=OrganizationSummary,
    summary="Get organization network summary",
    description="Return network-wide rating, branch comparison, and unanswered negative counts.",
)
async def get_organization_summary(
    org_identifier: str,
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
) -> OrganizationSummary:
    return await analytics_service.get_organization_summary(org_identifier)


@router.post(
    "/organizations/discover-branches",
    response_model=DiscoverBranchesResponse,
    summary="Discover 2GIS sibling branches",
    description="Discover sibling branches in 2GIS and optionally persist missing branches to DB.",
)
async def discover_branches(
    body: DiscoverBranchesRequest,
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
) -> DiscoverBranchesResponse:
    org_name, candidates, created = await sync_service.discover_branches(
        body.target,
        add_missing=body.add_to_db,
        limit=body.limit,
    )
    return DiscoverBranchesResponse(
        organization_name=org_name,
        discovered_count=len(candidates),
        added_count=len(created),
        candidates=candidates,
        created_location_ids=[loc.id for loc in created],
    )


@router.get(
    "/locations",
    response_model=LocationListResponse,
    summary="List locations / branches",
    description="List registered locations with attached sources and sync status.",
)
async def list_locations(
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    org_id: Annotated[UUID | None, Query(description="Filter by organization UUID.")] = None,
    org_name: Annotated[
        str | None, Query(description="Filter by organization name substring.")
    ] = None,
) -> LocationListResponse:
    items = await query_service.list_locations(org_id=org_id, org_name=org_name)
    return LocationListResponse(total=len(items), items=items)


@router.post(
    "/locations",
    response_model=LocationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create location from map URL(s)",
    description="Create a branch, resolve map URLs, and immediately validate geo coordinates.",
)
async def create_location(
    body: LocationCreateRequest,
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> LocationResponse:
    location, _ = await sync_service.add_location_with_urls(
        org_name=body.org_name,
        location_name=body.name,
        urls=body.urls,
        address=body.address,
    )
    return await query_service.get_location_detail(location.id)


@router.get(
    "/locations/{location_id}",
    response_model=LocationResponse,
    summary="Get location details",
    description="Return location metadata, attached provider sources, and geo validation warnings.",
)
async def get_location_detail(
    location_id: UUID,
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> LocationResponse:
    return await query_service.get_location_detail(location_id)


@router.delete(
    "/locations/{location_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete location",
    description="Delete a location and cascade its sources, reviews, snapshots, and sync runs.",
)
async def delete_location(
    location_id: UUID,
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> Response:
    await query_service.delete_location(location_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/locations/{location_id}/sources",
    response_model=LocationSourceAttachResponse,
    summary="Attach or update map source on location",
    description=(
        "Resolve a 2GIS/Google/Yandex URL, attach it to the location, and check GEO_MISMATCH."
    ),
)
async def attach_location_source(
    location_id: UUID,
    body: LocationSourceCreateRequest,
    sync_service: Annotated[SyncService, Depends(get_sync_service)],
) -> LocationSourceAttachResponse:
    source, warnings = await sync_service.add_source_to_location(location_id, body.url)
    return LocationSourceAttachResponse(
        location_id=location_id,
        source=_map_source_summary(source),
        validation_warnings=[GeoWarning.model_validate(w) for w in warnings],
    )
