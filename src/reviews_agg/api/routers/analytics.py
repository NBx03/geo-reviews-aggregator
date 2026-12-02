"""Business analytics, insights, trends, benchmark, and pivot endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status

from reviews_agg.api.dependencies import get_analytics_service
from reviews_agg.api.routers._filters import analytics_filters_dep, split_csv_values
from reviews_agg.schemas.api import (
    ANALYTICS_PIVOT_OPENAPI_EXAMPLES,
    MAX_PG_INT32,
    AnalyticsFilterParams,
    AnalyticsPivotRequest,
    AnalyticsPivotResponse,
    AttentionQueueResponse,
    AttentionSortBy,
    BenchmarkGroupBy,
    BenchmarkResponse,
    KeywordSentimentResponse,
    RatingChangeDirection,
    RatingChangesResponse,
    TrendGranularity,
    TrendsResponse,
)
from reviews_agg.schemas.domain import LocationInsights
from reviews_agg.services.analytics_service import AnalyticsService

router = APIRouter(prefix="/api/v1", tags=["Analytics"])


@router.get(
    "/locations/{location_id}/insights",
    response_model=LocationInsights,
    summary="Get full business insights for a location",
    description=(
        "Return full location analytics including sources comparison, rating distribution, "
        "review topics (facts), reactions, snapshot dynamics, and unanswered negative reviews."
    ),
)
async def get_location_insights(
    location_id: UUID,
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    attention_limit: Annotated[
        int, Query(ge=1, le=50, description="Max unanswered negative reviews.")
    ] = 5,
    history_limit: Annotated[
        int, Query(ge=1, le=100, description="Max recent review history entries.")
    ] = 10,
) -> LocationInsights:
    return await analytics_service.get_location_insights(
        location_id,
        attention_limit=attention_limit,
        history_limit=history_limit,
    )


@router.get(
    "/analytics/trends",
    response_model=TrendsResponse,
    summary="Get time-series review trends",
    description=(
        "Aggregate review volume, average rating, negative share, reply rate, and photo counts "
        "by day, week, or month, optionally split by provider."
    ),
)
async def get_analytics_trends(
    filters: Annotated[AnalyticsFilterParams, Depends(analytics_filters_dep)],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    granularity: Annotated[
        TrendGranularity, Query(description="Time bucket granularity: day, week, or month.")
    ] = "month",
    split_by_provider: Annotated[
        bool, Query(description="Split each time bucket by map provider.")
    ] = False,
) -> TrendsResponse:
    return await analytics_service.get_trends(
        filters,
        granularity=granularity,
        split_by_provider=split_by_provider,
    )


@router.get(
    "/analytics/benchmark",
    response_model=BenchmarkResponse,
    summary="Benchmark providers or branches",
    description=(
        "Compare platforms (2GIS vs Google vs Yandex) or branches on average rating, "
        "negative share, response SLA rates, median reply time (hours), and card metadata."
    ),
)
async def get_analytics_benchmark(
    filters: Annotated[AnalyticsFilterParams, Depends(analytics_filters_dep)],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    group_by: Annotated[
        BenchmarkGroupBy, Query(description="Grouping dimension: provider or location.")
    ] = "provider",
) -> BenchmarkResponse:
    return await analytics_service.get_benchmark(filters, group_by=group_by)


@router.get(
    "/analytics/rating-changes",
    response_model=RatingChangesResponse,
    summary="Audit rating upgrades, downgrades, and deletions",
    description=(
        "Inspect review mutations and source deletions across review_history and "
        "reviews.is_deleted_at_source."
    ),
)
async def get_analytics_rating_changes(
    filters: Annotated[AnalyticsFilterParams, Depends(analytics_filters_dep)],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    direction: Annotated[
        RatingChangeDirection,
        Query(description="Filter events: all, upgrade, downgrade, or deleted."),
    ] = "all",
    limit: Annotated[int, Query(ge=1, le=500, description="Page size (1..500).")] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_PG_INT32, description="Pagination offset.")] = 0,
) -> RatingChangesResponse:
    return await analytics_service.get_rating_changes(
        filters,
        direction=direction,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/analytics/attention",
    response_model=AttentionQueueResponse,
    summary="Prioritized queue of problematic reviews",
    description=(
        "List active negative reviews (default 1–3★ without an official reply) "
        "with overdue wait hours/days and priority ordering."
    ),
)
async def get_analytics_attention_queue(
    filters: Annotated[AnalyticsFilterParams, Depends(analytics_filters_dep)],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    max_rating: Annotated[int, Query(ge=1, le=5, description="Maximum star rating.")] = 3,
    unanswered_only: Annotated[
        bool, Query(description="Include only reviews without an official reply.")
    ] = True,
    sort_by: Annotated[
        AttentionSortBy, Query(description="Queue sort order: priority, newest, or oldest.")
    ] = "priority",
    limit: Annotated[int, Query(ge=1, le=500, description="Page size (1..500).")] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_PG_INT32, description="Pagination offset.")] = 0,
) -> AttentionQueueResponse:
    return await analytics_service.get_attention_queue(
        filters,
        max_rating=max_rating,
        unanswered_only=unanswered_only,
        sort_by=sort_by,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/analytics/keywords",
    response_model=KeywordSentimentResponse,
    summary="Keyword sentiment analysis",
    description=(
        "Count mentions, share of reviews, average rating, positive/neutral/negative counts, "
        "and negative snippets for up to 20 keywords."
    ),
)
async def get_analytics_keyword_sentiment(
    filters: Annotated[AnalyticsFilterParams, Depends(analytics_filters_dep)],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
    keywords: Annotated[
        list[str],
        Query(description="Keywords/roots (comma-separated or repeated, max 20)."),
    ],
    search_in_replies: Annotated[
        bool, Query(description="Also match keywords inside official business replies.")
    ] = False,
) -> KeywordSentimentResponse:
    parsed_keywords = split_csv_values(keywords) or []
    if not parsed_keywords or len(parsed_keywords) > 20:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide between 1 and 20 non-empty keywords.",
        )
    return await analytics_service.get_keyword_sentiment(
        filters,
        keywords=parsed_keywords,
        search_in_replies=search_in_replies,
    )


@router.post(
    "/analytics/pivot",
    response_model=AnalyticsPivotResponse,
    summary="Universal pivot table analytics constructor",
    description=(
        "Slice reviews using the recursive boolean DSL (AND/OR/NOT) and aggregate across "
        "1 or 2 custom dimensions with median reply time and shares."
    ),
)
async def post_analytics_pivot(
    body: Annotated[
        AnalyticsPivotRequest,
        Body(openapi_examples=ANALYTICS_PIVOT_OPENAPI_EXAMPLES),
    ],
    analytics_service: Annotated[AnalyticsService, Depends(get_analytics_service)],
) -> AnalyticsPivotResponse:
    return await analytics_service.get_pivot(body)
