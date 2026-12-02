"""Review querying, boolean DSL search, detail, and export endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from pydantic import ValidationError

from reviews_agg.api.dependencies import get_query_service
from reviews_agg.db.models import ProviderType
from reviews_agg.schemas.api import (
    REVIEW_SEARCH_OPENAPI_EXAMPLES,
    DeletedFilterMode,
    ExportFormat,
    ReviewDetailResponse,
    ReviewFilterParams,
    ReviewSearchRequest,
    ReviewSearchResponse,
    ReviewSortField,
    SortOrder,
)
from reviews_agg.services.query_service import MAX_EXPORT_ROWS, ReviewQueryService

router = APIRouter(prefix="/api/v1/reviews", tags=["Reviews"])


def _split_csv_values(raw_values: list[str] | None) -> list[str] | None:
    if not raw_values:
        return None
    parts: list[str] = []
    for item in raw_values:
        for chunk in item.split(","):
            cleaned = chunk.strip()
            if cleaned:
                parts.append(cleaned)
    return parts or None


def _parse_providers(raw_values: list[str] | None) -> list[ProviderType] | None:
    parts = _split_csv_values(raw_values)
    if parts is None:
        return None
    try:
        return [ProviderType(p) for p in parts]
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid provider value in {parts!r}. Allowed: 2gis, google, yandex.",
        ) from exc


def _parse_uuids(raw_values: list[str] | None) -> list[UUID] | None:
    parts = _split_csv_values(raw_values)
    if parts is None:
        return None
    try:
        return [UUID(val) for val in parts]
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid UUID value in {parts!r}.",
        ) from exc


def _parse_ratings(raw_values: list[str] | None) -> list[int] | None:
    parts = _split_csv_values(raw_values)
    if parts is None:
        return None
    parsed: list[int] = []
    for item in parts:
        try:
            rating_val = int(item)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid rating '{item}'; expected integer 1..5.",
            ) from exc
        if rating_val < 1 or rating_val > 5:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Rating '{rating_val}' must be between 1 and 5.",
            )
        parsed.append(rating_val)
    return parsed


def _build_filter_params(
    *,
    org_id: UUID | None = None,
    org_name: str | None = None,
    location_id: list[str] | None = None,
    provider: list[str] | None = None,
    source_subprovider: str | None = None,
    rating: list[str] | None = None,
    min_rating: int | None = None,
    max_rating: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    updated_from: str | None = None,
    updated_to: str | None = None,
    reply_date_from: str | None = None,
    reply_date_to: str | None = None,
    q: str | None = None,
    search_in_replies: bool = False,
    exclude_q: str | None = None,
    author: str | None = None,
    has_text: bool | None = None,
    has_photos: bool | None = None,
    has_reply: bool | None = None,
    is_deleted: DeletedFilterMode = "active",
    was_edited: bool | None = None,
    min_text_length: int | None = None,
    max_text_length: int | None = None,
    sort_by: ReviewSortField = "published_at",
    sort_order: SortOrder = "desc",
    limit: int = 50,
    offset: int = 0,
) -> ReviewFilterParams:
    try:
        return ReviewFilterParams(
            org_id=org_id,
            org_name=org_name,
            location_ids=_parse_uuids(location_id),
            providers=_parse_providers(provider),
            source_subprovider=source_subprovider,
            ratings=_parse_ratings(rating),
            min_rating=min_rating,
            max_rating=max_rating,
            date_from=date_from,
            date_to=date_to,
            updated_from=updated_from,
            updated_to=updated_to,
            reply_date_from=reply_date_from,
            reply_date_to=reply_date_to,
            q=q,
            search_in_replies=search_in_replies,
            exclude_q=exclude_q,
            author=author,
            has_text=has_text,
            has_photos=has_photos,
            has_reply=has_reply,
            is_deleted=is_deleted,
            was_edited=was_edited,
            min_text_length=min_text_length,
            max_text_length=max_text_length,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


def _review_filters_dep(
    org_id: Annotated[UUID | None, Query(description="Filter by organization UUID.")] = None,
    org_name: Annotated[
        str | None, Query(description="Case-insensitive substring match on organization name.")
    ] = None,
    location_id: Annotated[
        list[str] | None,
        Query(description="Location UUID(s), repeated or comma-separated."),
    ] = None,
    provider: Annotated[
        list[str] | None,
        Query(description="Provider(s): 2gis, google, yandex (repeated or comma-separated)."),
    ] = None,
    source_subprovider: Annotated[
        str | None, Query(description="Subprovider in author_meta (e.g. flamp, tbank).")
    ] = None,
    rating: Annotated[
        list[str] | None,
        Query(description="Exact star rating(s) 1..5, repeated or comma-separated."),
    ] = None,
    min_rating: Annotated[int | None, Query(ge=1, le=5, description="Minimum rating.")] = None,
    max_rating: Annotated[int | None, Query(ge=1, le=5, description="Maximum rating.")] = None,
    date_from: Annotated[
        str | None,
        Query(description="UTC start date or datetime (YYYY-MM-DD -> 00:00:00Z)."),
    ] = None,
    date_to: Annotated[
        str | None,
        Query(description="UTC end date or datetime (YYYY-MM-DD -> 23:59:59.999999Z)."),
    ] = None,
    updated_from: Annotated[
        str | None, Query(description="UTC start boundary for updated_at.")
    ] = None,
    updated_to: Annotated[
        str | None, Query(description="UTC end boundary for updated_at.")
    ] = None,
    reply_date_from: Annotated[
        str | None, Query(description="UTC start boundary for official_reply.replied_at.")
    ] = None,
    reply_date_to: Annotated[
        str | None, Query(description="UTC end boundary for official_reply.replied_at.")
    ] = None,
    q: Annotated[str | None, Query(description="Case-insensitive text search.")] = None,
    search_in_replies: Annotated[
        bool, Query(description="Also match q / exclude_q against official reply text.")
    ] = False,
    exclude_q: Annotated[
        str | None, Query(description="Exclude reviews containing substring.")
    ] = None,
    author: Annotated[
        str | None, Query(description="Case-insensitive substring match on author name.")
    ] = None,
    has_text: Annotated[bool | None, Query(description="Has non-empty trimmed text.")] = None,
    has_photos: Annotated[bool | None, Query(description="Has attached photos.")] = None,
    has_reply: Annotated[bool | None, Query(description="Has official business reply.")] = None,
    is_deleted: Annotated[
        DeletedFilterMode, Query(description="Visibility mode: active, deleted, or all.")
    ] = "active",
    was_edited: Annotated[
        bool | None, Query(description="Has rating/text changes in review_history.")
    ] = None,
    min_text_length: Annotated[
        int | None, Query(ge=0, description="Minimum review text character length.")
    ] = None,
    max_text_length: Annotated[
        int | None, Query(ge=0, description="Maximum review text character length.")
    ] = None,
    sort_by: Annotated[ReviewSortField, Query(description="Sort field.")] = "published_at",
    sort_order: Annotated[SortOrder, Query(description="Sort order: desc or asc.")] = "desc",
    limit: Annotated[int, Query(ge=1, le=500, description="Page size (1..500).")] = 50,
    offset: Annotated[int, Query(ge=0, description="Pagination offset.")] = 0,
) -> ReviewFilterParams:
    return _build_filter_params(
        org_id=org_id,
        org_name=org_name,
        location_id=location_id,
        provider=provider,
        source_subprovider=source_subprovider,
        rating=rating,
        min_rating=min_rating,
        max_rating=max_rating,
        date_from=date_from,
        date_to=date_to,
        updated_from=updated_from,
        updated_to=updated_to,
        reply_date_from=reply_date_from,
        reply_date_to=reply_date_to,
        q=q,
        search_in_replies=search_in_replies,
        exclude_q=exclude_q,
        author=author,
        has_text=has_text,
        has_photos=has_photos,
        has_reply=has_reply,
        is_deleted=is_deleted,
        was_edited=was_edited,
        min_text_length=min_text_length,
        max_text_length=max_text_length,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )


def _export_filters_dep(
    org_id: Annotated[UUID | None, Query(description="Filter by organization UUID.")] = None,
    org_name: Annotated[
        str | None, Query(description="Case-insensitive substring match on organization name.")
    ] = None,
    location_id: Annotated[
        list[str] | None,
        Query(description="Location UUID(s), repeated or comma-separated."),
    ] = None,
    provider: Annotated[
        list[str] | None,
        Query(description="Provider(s): 2gis, google, yandex (repeated or comma-separated)."),
    ] = None,
    source_subprovider: Annotated[
        str | None, Query(description="Subprovider in author_meta (e.g. flamp, tbank).")
    ] = None,
    rating: Annotated[
        list[str] | None,
        Query(description="Exact star rating(s) 1..5, repeated or comma-separated."),
    ] = None,
    min_rating: Annotated[int | None, Query(ge=1, le=5, description="Minimum rating.")] = None,
    max_rating: Annotated[int | None, Query(ge=1, le=5, description="Maximum rating.")] = None,
    date_from: Annotated[
        str | None,
        Query(description="UTC start date or datetime (YYYY-MM-DD -> 00:00:00Z)."),
    ] = None,
    date_to: Annotated[
        str | None,
        Query(description="UTC end date or datetime (YYYY-MM-DD -> 23:59:59.999999Z)."),
    ] = None,
    updated_from: Annotated[
        str | None, Query(description="UTC start boundary for updated_at.")
    ] = None,
    updated_to: Annotated[
        str | None, Query(description="UTC end boundary for updated_at.")
    ] = None,
    reply_date_from: Annotated[
        str | None, Query(description="UTC start boundary for official_reply.replied_at.")
    ] = None,
    reply_date_to: Annotated[
        str | None, Query(description="UTC end boundary for official_reply.replied_at.")
    ] = None,
    q: Annotated[str | None, Query(description="Case-insensitive text search.")] = None,
    search_in_replies: Annotated[
        bool, Query(description="Also match q / exclude_q against official reply text.")
    ] = False,
    exclude_q: Annotated[
        str | None, Query(description="Exclude reviews containing substring.")
    ] = None,
    author: Annotated[
        str | None, Query(description="Case-insensitive substring match on author name.")
    ] = None,
    has_text: Annotated[bool | None, Query(description="Has non-empty trimmed text.")] = None,
    has_photos: Annotated[bool | None, Query(description="Has attached photos.")] = None,
    has_reply: Annotated[bool | None, Query(description="Has official business reply.")] = None,
    is_deleted: Annotated[
        DeletedFilterMode, Query(description="Visibility mode: active, deleted, or all.")
    ] = "active",
    was_edited: Annotated[
        bool | None, Query(description="Has rating/text changes in review_history.")
    ] = None,
    min_text_length: Annotated[
        int | None, Query(ge=0, description="Minimum review text character length.")
    ] = None,
    max_text_length: Annotated[
        int | None, Query(ge=0, description="Maximum review text character length.")
    ] = None,
    sort_by: Annotated[ReviewSortField, Query(description="Sort field.")] = "published_at",
    sort_order: Annotated[SortOrder, Query(description="Sort order: desc or asc.")] = "desc",
    offset: Annotated[int, Query(ge=0, description="Export offset.")] = 0,
) -> ReviewFilterParams:
    return _build_filter_params(
        org_id=org_id,
        org_name=org_name,
        location_id=location_id,
        provider=provider,
        source_subprovider=source_subprovider,
        rating=rating,
        min_rating=min_rating,
        max_rating=max_rating,
        date_from=date_from,
        date_to=date_to,
        updated_from=updated_from,
        updated_to=updated_to,
        reply_date_from=reply_date_from,
        reply_date_to=reply_date_to,
        q=q,
        search_in_replies=search_in_replies,
        exclude_q=exclude_q,
        author=author,
        has_text=has_text,
        has_photos=has_photos,
        has_reply=has_reply,
        is_deleted=is_deleted,
        was_edited=was_edited,
        min_text_length=min_text_length,
        max_text_length=max_text_length,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=500,
        offset=offset,
    )


@router.get(
    "",
    response_model=ReviewSearchResponse,
    summary="Universal review filter & slice aggregations",
    description=(
        "Filter reviews using any combination of organization, location, provider, rating, "
        "date range, text search, media/reply presence, edit history, and soft-delete filters. "
        "Returns paginated items together with real-time slice aggregations."
    ),
)
async def list_filtered_reviews(
    filters: Annotated[ReviewFilterParams, Depends(_review_filters_dep)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> ReviewSearchResponse:
    return await query_service.search_reviews(filters)


@router.post(
    "/search",
    response_model=ReviewSearchResponse,
    summary="Boolean DSL review search (AND / OR / NOT)",
    description=(
        "Execute complex nested boolean queries over reviews using whitelisted fields and "
        "operators, returning matching items and slice aggregations."
    ),
)
async def search_reviews_boolean_dsl(
    body: Annotated[
        ReviewSearchRequest,
        Body(openapi_examples=REVIEW_SEARCH_OPENAPI_EXAMPLES),
    ],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> ReviewSearchResponse:
    return await query_service.search_reviews_dsl(body)


@router.get(
    "/export",
    summary="Export filtered reviews (CSV / XLSX / JSON)",
    description=(
        "Export up to 10,000 filtered reviews as a downloadable CSV (UTF-8 BOM), "
        "formatted XLSX workbook, or JSON array."
    ),
)
async def export_filtered_reviews(
    filters: Annotated[ReviewFilterParams, Depends(_export_filters_dep)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    export_format: Annotated[
        ExportFormat, Query(alias="format", description="Export format: csv, xlsx, or json.")
    ] = "csv",
    limit: Annotated[
        int, Query(ge=1, le=MAX_EXPORT_ROWS, description="Max rows to export (up to 10,000).")
    ] = MAX_EXPORT_ROWS,
) -> Response:
    content, media_type, filename = await query_service.export_reviews(
        filters,
        export_format=export_format,
        max_rows=limit,
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/{review_id}",
    response_model=ReviewDetailResponse,
    summary="Get review details & change history",
    description="Return a single review with extracted_details and chronological review_history.",
)
async def get_review_detail(
    review_id: UUID,
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> ReviewDetailResponse:
    return await query_service.get_review_detail(review_id)
