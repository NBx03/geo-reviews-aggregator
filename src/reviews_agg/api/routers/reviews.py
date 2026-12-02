"""Review querying, boolean DSL search, detail, and streaming export endpoints."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from reviews_agg.api.dependencies import get_query_service
from reviews_agg.api.routers._filters import (
    parse_days_of_week,
    parse_providers,
    parse_ratings,
    parse_uuids,
)
from reviews_agg.schemas.api import (
    MAX_PG_INT32,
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


def _build_filter_params(
    *,
    limit: int = 50,
    offset: int = 0,
    **raw_filters: Any,
) -> ReviewFilterParams:
    try:
        return ReviewFilterParams(
            org_id=raw_filters.get("org_id"),
            org_name=raw_filters.get("org_name"),
            location_ids=parse_uuids(raw_filters.get("location_id")),
            providers=parse_providers(raw_filters.get("provider")),
            source_subprovider=raw_filters.get("source_subprovider"),
            ratings=parse_ratings(raw_filters.get("rating")),
            min_rating=raw_filters.get("min_rating"),
            max_rating=raw_filters.get("max_rating"),
            date_from=raw_filters.get("date_from"),
            date_to=raw_filters.get("date_to"),
            updated_from=raw_filters.get("updated_from"),
            updated_to=raw_filters.get("updated_to"),
            reply_date_from=raw_filters.get("reply_date_from"),
            reply_date_to=raw_filters.get("reply_date_to"),
            q=raw_filters.get("q"),
            search_in_replies=raw_filters.get("search_in_replies", False),
            exclude_q=raw_filters.get("exclude_q"),
            author=raw_filters.get("author"),
            has_text=raw_filters.get("has_text"),
            has_photos=raw_filters.get("has_photos"),
            has_reply=raw_filters.get("has_reply"),
            is_deleted=raw_filters.get("is_deleted", "active"),
            was_edited=raw_filters.get("was_edited"),
            min_text_length=raw_filters.get("min_text_length"),
            max_text_length=raw_filters.get("max_text_length"),
            min_reply_time_hours=raw_filters.get("min_reply_time_hours"),
            max_reply_time_hours=raw_filters.get("max_reply_time_hours"),
            days_of_week=parse_days_of_week(raw_filters.get("days_of_week")),
            sub_rating_aspect=raw_filters.get("sub_rating_aspect"),
            min_sub_rating=raw_filters.get("min_sub_rating"),
            max_sub_rating=raw_filters.get("max_sub_rating"),
            sort_by=raw_filters.get("sort_by", "published_at"),
            sort_order=raw_filters.get("sort_order", "desc"),
            limit=limit,
            offset=offset,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


def _review_base_filters_dep(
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
        int | None,
        Query(ge=0, le=MAX_PG_INT32, description="Minimum review text character length."),
    ] = None,
    max_text_length: Annotated[
        int | None,
        Query(ge=0, le=MAX_PG_INT32, description="Maximum review text character length."),
    ] = None,
    min_reply_time_hours: Annotated[
        float | None,
        Query(
            ge=0.0,
            allow_inf_nan=False,
            description="Minimum company reply delay in hours.",
        ),
    ] = None,
    max_reply_time_hours: Annotated[
        float | None,
        Query(
            ge=0.0,
            allow_inf_nan=False,
            description="Maximum company reply delay in hours.",
        ),
    ] = None,
    days_of_week: Annotated[
        list[str] | None,
        Query(description="ISO weekday(s) 1=Mon..7=Sun, repeated or comma-separated."),
    ] = None,
    sub_rating_aspect: Annotated[
        str | None,
        Query(description="Google sub-rating aspect name (e.g. 'Сервис', 'Еда')."),
    ] = None,
    min_sub_rating: Annotated[
        int | None, Query(ge=1, le=5, description="Minimum score for sub_rating_aspect.")
    ] = None,
    max_sub_rating: Annotated[
        int | None, Query(ge=1, le=5, description="Maximum score for sub_rating_aspect.")
    ] = None,
    sort_by: Annotated[ReviewSortField, Query(description="Sort field.")] = "published_at",
    sort_order: Annotated[SortOrder, Query(description="Sort order: desc or asc.")] = "desc",
) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "org_name": org_name,
        "location_id": location_id,
        "provider": provider,
        "source_subprovider": source_subprovider,
        "rating": rating,
        "min_rating": min_rating,
        "max_rating": max_rating,
        "date_from": date_from,
        "date_to": date_to,
        "updated_from": updated_from,
        "updated_to": updated_to,
        "reply_date_from": reply_date_from,
        "reply_date_to": reply_date_to,
        "q": q,
        "search_in_replies": search_in_replies,
        "exclude_q": exclude_q,
        "author": author,
        "has_text": has_text,
        "has_photos": has_photos,
        "has_reply": has_reply,
        "is_deleted": is_deleted,
        "was_edited": was_edited,
        "min_text_length": min_text_length,
        "max_text_length": max_text_length,
        "min_reply_time_hours": min_reply_time_hours,
        "max_reply_time_hours": max_reply_time_hours,
        "days_of_week": days_of_week,
        "sub_rating_aspect": sub_rating_aspect,
        "min_sub_rating": min_sub_rating,
        "max_sub_rating": max_sub_rating,
        "sort_by": sort_by,
        "sort_order": sort_order,
    }


@router.get(
    "",
    response_model=ReviewSearchResponse,
    summary="Universal review filter & slice aggregations",
    description=(
        "Filter reviews using any combination of organization, location, provider, rating, "
        "date range, text search, reply SLA, ISO weekday, Google sub-ratings, media/reply "
        "presence, edit history, and soft-delete filters."
    ),
)
async def list_filtered_reviews(
    base_filters: Annotated[dict[str, Any], Depends(_review_base_filters_dep)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    limit: Annotated[int, Query(ge=1, le=500, description="Page size (1..500).")] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_PG_INT32, description="Pagination offset.")] = 0,
) -> ReviewSearchResponse:
    filters = _build_filter_params(limit=limit, offset=offset, **base_filters)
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
    summary="Export filtered reviews (CSV / JSONL / XLSX / JSON)",
    description=(
        "Export up to 10,000 filtered reviews. CSV (UTF-8 BOM) and JSONL (NDJSON) are "
        "streamed in 500-row chunks via StreamingResponse."
    ),
)
async def export_filtered_reviews(
    base_filters: Annotated[dict[str, Any], Depends(_review_base_filters_dep)],
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
    export_format: Annotated[
        ExportFormat,
        Query(alias="format", description="Export format: csv, jsonl, xlsx, or json."),
    ] = "csv",
    limit: Annotated[
        int, Query(ge=1, le=MAX_EXPORT_ROWS, description="Max rows to export (up to 10,000).")
    ] = MAX_EXPORT_ROWS,
    offset: Annotated[int, Query(ge=0, le=MAX_PG_INT32, description="Export offset.")] = 0,
) -> Response:
    filters = _build_filter_params(limit=500, offset=offset, **base_filters)
    if export_format in {"csv", "jsonl"}:
        media_type = (
            "text/csv; charset=utf-8"
            if export_format == "csv"
            else "application/x-ndjson; charset=utf-8"
        )
        filename = f"reviews_export.{export_format}"
        return StreamingResponse(
            query_service.stream_export_reviews(
                filters,
                export_format=export_format,  # type: ignore[arg-type]
                max_rows=limit,
            ),
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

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
