"""Analytics service for business insights, trends, benchmarks, and pivot aggregations."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from reviews_agg.db.models import (
    Location,
    LocationSource,
    Organization,
    ProviderType,
    Review,
    ReviewChangeType,
    ReviewHistory,
    SourceSnapshot,
)
from reviews_agg.repositories import (
    count_deleted_reviews,
    count_source_snapshots,
    count_unanswered_negative_by_locations,
    get_location_with_sources,
    get_organization_with_locations,
    get_previous_and_latest_snapshots,
    get_unanswered_negative_reviews,
    list_review_history,
)
from reviews_agg.schemas.api import (
    AnalyticsFilterParams,
    AnalyticsPivotRequest,
    AnalyticsPivotResponse,
    AttentionQueueItem,
    AttentionQueueResponse,
    AttentionQueueSummary,
    AttentionSortBy,
    BenchmarkGroupBy,
    BenchmarkResponse,
    BenchmarkRow,
    KeywordSentimentItem,
    KeywordSentimentResponse,
    PivotBucket,
    PivotDimension,
    RatingChangeDirection,
    RatingChangeItem,
    RatingChangesResponse,
    RatingChangesSummary,
    RatingChangeType,
    SnapshotSeriesPoint,
    TrendBucket,
    TrendGranularity,
    TrendsResponse,
)
from reviews_agg.schemas.domain import (
    AttentionReviewItem,
    BranchComparisonRow,
    GeoWarning,
    LocationInsights,
    OrganizationSummary,
    RatingBar,
    ReviewFact,
    ReviewHistoryItem,
    SnapshotDelta,
    SourceComparisonRow,
    SourceMetadata,
)
from reviews_agg.services.query_service import (
    EFFECTIVE_DATE_EXPR,
    HAS_PHOTOS_EXPR,
    HAS_REPLY_EXPR,
    REPLY_AT_EXPR,
    SUBPROVIDER_EXPR,
    ReviewQueryService,
    ilike_contains,
    tree_references_field,
)
from reviews_agg.services.rating import calculate_weighted_rating

_PROVIDER_LABELS: dict[ProviderType, str] = {
    ProviderType.TWOGIS: "2ГИС",
    ProviderType.GOOGLE: "Google Maps",
    ProviderType.YANDEX: "Яндекс Карты",
}

_DAY_OF_WEEK_LABELS: dict[int, str] = {
    1: "Mon",
    2: "Tue",
    3: "Wed",
    4: "Thu",
    5: "Fri",
    6: "Sat",
    7: "Sun",
}

_VALID_REPLY_TIME_FILTER = and_(
    HAS_REPLY_EXPR,
    Review.published_at.is_not(None),
    REPLY_AT_EXPR.is_not(None),
    REPLY_AT_EXPR >= Review.published_at,
)
_REPLY_DELAY_HOURS_EXPR = func.extract("epoch", REPLY_AT_EXPR - Review.published_at) / 3600.0
_MEDIAN_REPLY_HOURS_EXPR = (
    func.percentile_cont(0.5)
    .within_group(_REPLY_DELAY_HOURS_EXPR)
    .filter(_VALID_REPLY_TIME_FILTER)
)


def _pct(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(part * 100.0 / total, 2)


def _snippet(text: str | None, max_len: int = 160) -> str | None:
    if not text:
        return None
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 3]}..."


def _parse_source_metadata(source: LocationSource) -> SourceMetadata | None:
    if not source.source_metadata:
        return None
    try:
        return SourceMetadata.model_validate(source.source_metadata)
    except Exception:
        return None


def _extract_average_check_rub(sources: list[LocationSource]) -> int | None:
    checks = [
        meta.average_check_rub
        for src in sources
        if (meta := _parse_source_metadata(src)) is not None
        and meta.average_check_rub is not None
    ]
    if not checks:
        return None
    return round(sum(checks) / len(checks))


def _extract_sub_ratings_avg(sources: list[LocationSource]) -> dict[str, float]:
    buckets: dict[str, list[float]] = {}
    for src in sources:
        meta = _parse_source_metadata(src)
        if meta is None:
            continue
        raw_sub = meta.extra.get("sub_ratings_avg")
        if not isinstance(raw_sub, dict):
            continue
        for key, val in raw_sub.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                buckets.setdefault(str(key), []).append(float(val))
    return {k: round(sum(vals) / len(vals), 2) for k, vals in buckets.items() if vals}


def _format_branch_label(row: BranchComparisonRow) -> str:
    if row.address and row.address not in row.location_name:
        return f"{row.location_name} ({row.address})"
    return row.location_name


class AnalyticsService:
    """Read-only analytical aggregations for locations, trends, benchmarks, and pivot queries."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self._query_service = ReviewQueryService(session_factory)

    async def get_location_insights(
        self,
        location_id: UUID,
        *,
        attention_limit: int = 5,
        history_limit: int = 10,
    ) -> LocationInsights:
        """Build a full business insight DTO for a single location."""
        async with self.session_factory() as session:
            location = await get_location_with_sources(session, location_id)
            if location is None:
                raise ValueError(f"Location {location_id} was not found.")

            rating_totals: dict[int, int] = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
            rating_breakdown_providers: list[ProviderType] = []
            average_check_rub: int | None = None
            average_check_text: str | None = None
            rubrics: list[str] = []
            seen_rubrics: set[str] = set()
            schedule_summary: str | None = None
            branch_count_at_source: int | None = None
            ai_summary: str | None = None
            facts_by_name: dict[str, ReviewFact] = {}
            emojis: dict[str, int] = {}
            dynamics: dict[ProviderType, SnapshotDelta] = {}
            backfill_status: dict[ProviderType, dict[str, Any]] = {}
            source_rows: list[SourceComparisonRow] = []

            for source in sorted(location.sources, key=lambda s: s.provider.value):
                breakdown = source.rating_breakdown or {}
                source_breakdown_sum = 0
                for star in (5, 4, 3, 2, 1):
                    star_count = int(breakdown.get(str(star), 0) or 0)
                    rating_totals[star] += star_count
                    source_breakdown_sum += star_count
                if source_breakdown_sum > 0:
                    rating_breakdown_providers.append(source.provider)

                meta = _parse_source_metadata(source)
                if meta is not None:
                    if average_check_rub is None and meta.average_check_rub is not None:
                        average_check_rub = meta.average_check_rub
                    if average_check_text is None and meta.average_check_text is not None:
                        average_check_text = meta.average_check_text
                    for rubric in meta.rubrics:
                        if rubric not in seen_rubrics:
                            seen_rubrics.add(rubric)
                            rubrics.append(rubric)
                    if schedule_summary is None and meta.schedule_summary is not None:
                        schedule_summary = meta.schedule_summary
                    if branch_count_at_source is None and meta.branch_count is not None:
                        branch_count_at_source = meta.branch_count
                    if ai_summary is None and meta.ai_summary is not None:
                        ai_summary = meta.ai_summary
                    for fact in meta.facts:
                        norm_key = fact.name.strip().lower()
                        if not norm_key:
                            continue
                        existing = facts_by_name.get(norm_key)
                        if existing is None:
                            facts_by_name[norm_key] = fact.model_copy()
                        else:
                            if existing.name.islower() and not fact.name.islower():
                                existing.name = fact.name.strip()
                            existing.positive_count += fact.positive_count
                            existing.negative_count += fact.negative_count
                            existing.total_count += fact.total_count
                    for emoji_key, emoji_count in meta.emojis.items():
                        emojis[emoji_key] = emojis.get(emoji_key, 0) + int(emoji_count)

                extra = meta.extra if meta is not None else {}
                raw_sub_ratings = extra.get("sub_ratings_avg")
                sub_ratings_avg = (
                    {
                        str(k): float(v)
                        for k, v in raw_sub_ratings.items()
                        if isinstance(v, (int, float)) and not isinstance(v, bool)
                    }
                    if isinstance(raw_sub_ratings, dict)
                    else {}
                )
                limited_view = bool(extra.get("limited_view", False))
                limited_view_reason = (
                    str(extra["limited_view_reason"]) if extra.get("limited_view_reason") else None
                )
                history_capped = bool(extra.get("history_capped", False))
                raw_cap_limit = extra.get("history_cap_limit")
                history_cap_limit = (
                    int(raw_cap_limit)
                    if isinstance(raw_cap_limit, int) and not isinstance(raw_cap_limit, bool)
                    else None
                )
                source_rows.append(
                    SourceComparisonRow(
                        provider=source.provider,
                        rating=source.rating,
                        ratings_count=source.ratings_count,
                        reviews_count=source.reviews_count,
                        average_check_rub=meta.average_check_rub if meta is not None else None,
                        average_check_text=meta.average_check_text if meta is not None else None,
                        sub_ratings_avg=sub_ratings_avg,
                        limited_view=limited_view,
                        limited_view_reason=limited_view_reason,
                        history_capped=history_capped,
                        history_cap_limit=history_cap_limit,
                        backfill_completed=source.backfill_completed,
                        backfill_offset=source.backfill_offset,
                        has_cursor=bool(source.backfill_cursor),
                        last_sync_status=(
                            source.last_sync_status.value if source.last_sync_status else None
                        ),
                        last_synced_at=source.last_synced_at,
                    )
                )

                backfill_status[source.provider] = {
                    "completed": source.backfill_completed,
                    "offset": source.backfill_offset,
                    "last_synced_at": (
                        source.last_synced_at.isoformat() if source.last_synced_at else None
                    ),
                    "last_sync_status": (
                        source.last_sync_status.value if source.last_sync_status else None
                    ),
                }

                prev_snap, latest_snap = await get_previous_and_latest_snapshots(session, source.id)
                snapshots_total = await count_source_snapshots(session, source.id)
                if latest_snap is not None:
                    rating_delta: Decimal | None = None
                    ratings_count_delta: int | None = None
                    reviews_count_delta: int | None = None
                    if prev_snap is not None:
                        if latest_snap.rating is not None and prev_snap.rating is not None:
                            rating_delta = latest_snap.rating - prev_snap.rating
                        if (
                            latest_snap.ratings_count is not None
                            and prev_snap.ratings_count is not None
                        ):
                            ratings_count_delta = (
                                latest_snap.ratings_count - prev_snap.ratings_count
                            )
                        if (
                            latest_snap.reviews_count is not None
                            and prev_snap.reviews_count is not None
                        ):
                            reviews_count_delta = (
                                latest_snap.reviews_count - prev_snap.reviews_count
                            )
                    dynamics[source.provider] = SnapshotDelta(
                        previous_captured_at=prev_snap.captured_at if prev_snap else None,
                        latest_captured_at=latest_snap.captured_at,
                        rating_delta=rating_delta,
                        ratings_count_delta=ratings_count_delta,
                        reviews_count_delta=reviews_count_delta,
                        snapshots_total=snapshots_total,
                    )

            total_breakdown = sum(rating_totals.values())
            rating_distribution = [
                RatingBar(
                    stars=star,
                    count=rating_totals[star],
                    share_percent=(
                        round(rating_totals[star] * 100.0 / total_breakdown, 1)
                        if total_breakdown > 0
                        else 0.0
                    ),
                )
                for star in (5, 4, 3, 2, 1)
            ]

            attention_rows, unanswered_negative_count = await get_unanswered_negative_reviews(
                session,
                location_id,
                limit=attention_limit,
            )
            attention_reviews = [
                AttentionReviewItem(
                    id=review.id,
                    provider=provider,
                    rating=review.rating,
                    text=review.text,
                    author_name=review.author_name,
                    published_at=review.published_at,
                )
                for review, provider in attention_rows
            ]

            deleted_reviews_count = await count_deleted_reviews(session, location_id)
            history_rows = await list_review_history(session, location_id, limit=history_limit)
            recent_history = [
                ReviewHistoryItem(
                    external_review_id=entry.external_review_id,
                    provider=provider,
                    change_type=entry.change_type.value,
                    changed_fields=list(entry.changed_fields or []),
                    old_rating=entry.old_rating,
                    new_rating=entry.new_rating,
                    recorded_at=entry.recorded_at,
                )
                for entry, provider in history_rows
            ]

            validation_warnings = [
                GeoWarning.model_validate(item) for item in (location.validation_warnings or [])
            ]

            return LocationInsights(
                organization_name=location.organization.name,
                location_id=location.id,
                location_name=location.name,
                address=location.address,
                weighted_rating=location.weighted_rating,
                total_ratings_count=location.total_ratings_count,
                total_reviews_count=location.total_reviews_count,
                validation_warnings=validation_warnings,
                average_check_rub=average_check_rub,
                average_check_text=average_check_text,
                rubrics=rubrics,
                schedule_summary=schedule_summary,
                branch_count_at_source=branch_count_at_source,
                ai_summary=ai_summary,
                rating_distribution=rating_distribution,
                rating_breakdown_providers=rating_breakdown_providers,
                rating_breakdown_total=total_breakdown,
                facts=sorted(
                    facts_by_name.values(),
                    key=lambda f: (-f.total_count, -f.positive_count, f.name.lower()),
                ),
                emojis=emojis,
                dynamics=dynamics,
                unanswered_negative_count=unanswered_negative_count,
                attention_reviews=attention_reviews,
                deleted_reviews_count=deleted_reviews_count,
                recent_history=recent_history,
                backfill_status=backfill_status,
                sources=source_rows,
            )

    async def get_organization_summary(self, org_identifier: str) -> OrganizationSummary:
        """Build a network-wide comparison summary across all branches of an organization."""
        async with self.session_factory() as session:
            org = await get_organization_with_locations(session, org_identifier)
            if org is None:
                raise ValueError(f"Organization '{org_identifier}' was not found.")

            locations = sorted(
                org.locations,
                key=lambda loc: (
                    loc.weighted_rating is None,
                    -(loc.weighted_rating or Decimal("0")),
                    loc.name,
                ),
            )
            unanswered_by_loc = await count_unanswered_negative_by_locations(
                session,
                [loc.id for loc in locations],
            )

            branches: list[BranchComparisonRow] = []
            for loc in locations:
                is_synced = bool(loc.sources) and not all(
                    src.last_synced_at is None for src in loc.sources
                )
                branches.append(
                    BranchComparisonRow(
                        location_id=loc.id,
                        location_name=loc.name,
                        address=loc.address,
                        weighted_rating=loc.weighted_rating,
                        total_ratings_count=loc.total_ratings_count,
                        total_reviews_count=loc.total_reviews_count,
                        average_check_rub=_extract_average_check_rub(list(loc.sources)),
                        unanswered_negative_count=unanswered_by_loc.get(loc.id, 0),
                        providers=[src.provider for src in loc.sources],
                        warnings_count=len(loc.validation_warnings or []),
                        is_synced=is_synced,
                    )
                )

            network_weighted_rating, _ = calculate_weighted_rating(
                [(loc.weighted_rating, loc.total_ratings_count) for loc in locations]
            )
            network_total_ratings = sum(loc.total_ratings_count for loc in locations)
            network_total_reviews = sum(loc.total_reviews_count for loc in locations)
            checks = [
                row.average_check_rub for row in branches if row.average_check_rub is not None
            ]
            total_unanswered = sum(row.unanswered_negative_count for row in branches)

            rated_branches = [row for row in branches if row.weighted_rating is not None]
            best_branch_name: str | None = None
            worst_branch_name: str | None = None
            if rated_branches:
                best_row = max(
                    rated_branches,
                    key=lambda r: (r.weighted_rating or Decimal("0"), r.total_ratings_count),
                )
                best_branch_name = _format_branch_label(best_row)
                if len(rated_branches) >= 2:
                    worst_row = min(
                        rated_branches,
                        key=lambda r: (r.weighted_rating or Decimal("0"), -r.total_ratings_count),
                    )
                    worst_branch_name = _format_branch_label(worst_row)

            return OrganizationSummary(
                organization_id=org.id,
                organization_name=org.name,
                branches_count=len(branches),
                network_weighted_rating=network_weighted_rating,
                network_total_ratings_count=network_total_ratings,
                network_total_reviews_count=network_total_reviews,
                average_check_min_rub=min(checks) if checks else None,
                average_check_max_rub=max(checks) if checks else None,
                total_unanswered_negative_count=total_unanswered,
                best_branch_name=best_branch_name,
                worst_branch_name=worst_branch_name,
                branches=branches,
            )

    async def get_trends(
        self,
        filters: AnalyticsFilterParams,
        *,
        granularity: TrendGranularity = "month",
        split_by_provider: bool = False,
    ) -> TrendsResponse:
        """Compute time-bucketed review trends and snapshot series for a single location."""
        where_clauses = self._query_service.build_filter_clauses(
            filters.to_review_filter_params(is_deleted="active")
        )
        period_expr = func.date_trunc(
            granularity,
            func.timezone("UTC", EFFECTIVE_DATE_EXPR),
        ).label("period_start")

        group_cols: list[Any] = [period_expr]
        select_cols: list[Any] = [
            period_expr,
            func.count(Review.id).label("reviews_count"),
            func.avg(Review.rating).label("avg_rating"),
            func.count(Review.id).filter(Review.rating <= 3).label("negative_count"),
            func.count(Review.id).filter(Review.rating >= 4).label("positive_count"),
            func.count(Review.id).filter(HAS_REPLY_EXPR).label("reply_count"),
            func.count(Review.id).filter(HAS_PHOTOS_EXPR).label("with_photos_count"),
        ]
        order_cols: list[Any] = [period_expr.asc()]

        if split_by_provider:
            select_cols.insert(1, LocationSource.provider.label("provider"))
            group_cols.append(LocationSource.provider)
            order_cols.append(LocationSource.provider.asc())

        stmt = (
            select(*select_cols)
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .group_by(*group_cols)
            .order_by(*order_cols)
        )

        snapshot_series: list[SnapshotSeriesPoint] = []
        async with self.session_factory() as session:
            rows = (await session.execute(stmt)).all()

            if filters.location_ids is not None and len(filters.location_ids) == 1:
                snap_clauses: list[ColumnElement[bool]] = [
                    LocationSource.location_id == filters.location_ids[0]
                ]
                if filters.providers is not None:
                    snap_clauses.append(LocationSource.provider.in_(filters.providers))
                if filters.date_from is not None:
                    snap_clauses.append(SourceSnapshot.captured_at >= filters.date_from)
                if filters.date_to is not None:
                    snap_clauses.append(SourceSnapshot.captured_at <= filters.date_to)

                snap_stmt = (
                    select(SourceSnapshot, LocationSource.provider)
                    .join(LocationSource, SourceSnapshot.location_source_id == LocationSource.id)
                    .where(*snap_clauses)
                    .order_by(SourceSnapshot.captured_at.asc(), SourceSnapshot.id.asc())
                )
                snap_rows = (await session.execute(snap_stmt)).all()
                snapshot_series = [
                    SnapshotSeriesPoint(
                        captured_at=snap.captured_at,
                        provider=prov,
                        rating=snap.rating,
                        ratings_count=snap.ratings_count,
                        reviews_count=snap.reviews_count,
                        average_check_rub=snap.average_check_rub,
                    )
                    for snap, prov in snap_rows
                ]

        buckets: list[TrendBucket] = []
        for row in rows:
            cnt = int(row.reviews_count or 0)
            neg_cnt = int(row.negative_count or 0)
            pos_cnt = int(row.positive_count or 0)
            reply_cnt = int(row.reply_count or 0)
            prov_val: str | None = None
            if split_by_provider and row.provider is not None:
                prov_val = (
                    row.provider.value
                    if isinstance(row.provider, ProviderType)
                    else str(row.provider)
                )
            buckets.append(
                TrendBucket(
                    period_start=row.period_start.date().isoformat(),
                    provider=prov_val,
                    reviews_count=cnt,
                    avg_rating=round(float(row.avg_rating), 2)
                    if row.avg_rating is not None
                    else None,
                    negative_count=neg_cnt,
                    negative_share_pct=_pct(neg_cnt, cnt),
                    positive_count=pos_cnt,
                    reply_rate_pct=_pct(reply_cnt, cnt),
                    with_photos_count=int(row.with_photos_count or 0),
                )
            )

        return TrendsResponse(
            granularity=granularity,
            split_by_provider=split_by_provider,
            buckets=buckets,
            snapshot_series=snapshot_series,
        )

    async def get_benchmark(
        self,
        filters: AnalyticsFilterParams,
        *,
        group_by: BenchmarkGroupBy = "provider",
    ) -> BenchmarkResponse:
        """Compare providers or locations with SLA response rates and median reply delay."""
        where_clauses = self._query_service.build_filter_clauses(
            filters.to_review_filter_params(is_deleted="active")
        )

        if group_by == "provider":
            select_keys: list[Any] = [LocationSource.provider.label("group_key")]
            group_cols: list[Any] = [LocationSource.provider]
        else:
            select_keys = [
                Location.id.label("group_key"),
                Location.name.label("group_label"),
            ]
            group_cols = [Location.id, Location.name]

        stmt = (
            select(
                *select_keys,
                func.count(Review.id).label("reviews_count"),
                func.avg(Review.rating).label("avg_rating"),
                func.count(Review.id).filter(Review.rating <= 3).label("negative_count"),
                func.count(Review.id).filter(Review.rating >= 4).label("positive_count"),
                func.count(Review.id).filter(HAS_REPLY_EXPR).label("reply_count"),
                func.count(Review.id)
                .filter(and_(Review.rating <= 3, HAS_REPLY_EXPR))
                .label("neg_reply_count"),
                _MEDIAN_REPLY_HOURS_EXPR.label("median_reply_hours"),
                func.count(Review.id).filter(HAS_PHOTOS_EXPR).label("with_photos_count"),
            )
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .group_by(*group_cols)
        )

        source_clauses: list[ColumnElement[bool]] = []
        if filters.org_id is not None:
            source_clauses.append(Organization.id == filters.org_id)
        if filters.org_name and filters.org_name.strip():
            source_clauses.append(ilike_contains(Organization.name, filters.org_name.strip()))
        if filters.location_ids is not None:
            source_clauses.append(Location.id.in_(filters.location_ids))
        if filters.providers is not None:
            source_clauses.append(LocationSource.provider.in_(filters.providers))

        src_stmt = (
            select(LocationSource)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*source_clauses)
        )

        async with self.session_factory() as session:
            agg_rows = (await session.execute(stmt)).all()
            sources = list((await session.execute(src_stmt)).scalars().all())

        sources_by_key: dict[str, list[LocationSource]] = {}
        for src in sources:
            src_key = src.provider.value if group_by == "provider" else str(src.location_id)
            sources_by_key.setdefault(src_key, []).append(src)

        benchmark_rows: list[BenchmarkRow] = []
        for row in agg_rows:
            if group_by == "provider":
                prov = (
                    row.group_key
                    if isinstance(row.group_key, ProviderType)
                    else ProviderType(str(row.group_key))
                )
                key = prov.value
                label = _PROVIDER_LABELS.get(prov, prov.value)
            else:
                key = str(row.group_key)
                label = str(row.group_label)

            cnt = int(row.reviews_count or 0)
            neg_cnt = int(row.negative_count or 0)
            pos_cnt = int(row.positive_count or 0)
            reply_cnt = int(row.reply_count or 0)
            neg_reply_cnt = int(row.neg_reply_count or 0)
            photos_cnt = int(row.with_photos_count or 0)

            matching_sources = sources_by_key.get(key, [])
            official_rating: Decimal | None = None
            official_ratings_count: int | None = None
            if matching_sources:
                weighted_val, total_cnt = calculate_weighted_rating(
                    [(s.rating, s.ratings_count) for s in matching_sources]
                )
                official_rating = weighted_val
                if any(s.ratings_count is not None for s in matching_sources):
                    official_ratings_count = total_cnt

            benchmark_rows.append(
                BenchmarkRow(
                    key=key,
                    label=label,
                    reviews_count=cnt,
                    avg_rating=round(float(row.avg_rating), 2)
                    if row.avg_rating is not None
                    else None,
                    negative_share_pct=_pct(neg_cnt, cnt),
                    positive_share_pct=_pct(pos_cnt, cnt),
                    response_rate_pct=_pct(reply_cnt, cnt),
                    negative_response_rate_pct=_pct(neg_reply_cnt, neg_cnt)
                    if neg_cnt > 0
                    else None,
                    median_reply_time_hours=(
                        round(float(row.median_reply_hours), 2)
                        if row.median_reply_hours is not None
                        else None
                    ),
                    with_photos_share_pct=_pct(photos_cnt, cnt),
                    official_rating=official_rating,
                    official_ratings_count=official_ratings_count,
                    avg_check_rub=_extract_average_check_rub(matching_sources),
                    sub_ratings_avg=_extract_sub_ratings_avg(matching_sources),
                )
            )

        benchmark_rows.sort(key=lambda r: (-r.reviews_count, r.label.lower()))
        return BenchmarkResponse(group_by=group_by, rows=benchmark_rows)

    async def get_rating_changes(
        self,
        filters: AnalyticsFilterParams,
        *,
        direction: RatingChangeDirection = "all",
        limit: int = 50,
        offset: int = 0,
    ) -> RatingChangesResponse:
        """Audit rating upgrades, downgrades, text edits, and source deletions."""
        entity_clauses: list[ColumnElement[bool]] = []
        if filters.org_id is not None:
            entity_clauses.append(Organization.id == filters.org_id)
        if filters.org_name and filters.org_name.strip():
            entity_clauses.append(ilike_contains(Organization.name, filters.org_name.strip()))
        if filters.location_ids is not None:
            entity_clauses.append(Location.id.in_(filters.location_ids))
        if filters.providers is not None:
            entity_clauses.append(LocationSource.provider.in_(filters.providers))

        history_clauses = list(entity_clauses)
        if filters.date_from is not None:
            history_clauses.append(ReviewHistory.recorded_at >= filters.date_from)
        if filters.date_to is not None:
            history_clauses.append(ReviewHistory.recorded_at <= filters.date_to)

        hist_stmt = (
            select(
                ReviewHistory,
                Review,
                LocationSource.provider,
                Location.id,
                Location.name,
            )
            .join(Review, ReviewHistory.review_id == Review.id)
            .join(LocationSource, ReviewHistory.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*history_clauses)
            .order_by(ReviewHistory.recorded_at.desc(), ReviewHistory.id.desc())
        )

        # Fallback for deleted reviews that lack an explicit DELETED_AT_SOURCE history row.
        deleted_ts_expr = func.coalesce(Review.deleted_at_source_at, Review.updated_at)
        orphan_deleted_clauses = [
            *entity_clauses,
            Review.is_deleted_at_source.is_(True),
            ~exists(
                select(ReviewHistory.id).where(
                    ReviewHistory.review_id == Review.id,
                    ReviewHistory.change_type == ReviewChangeType.DELETED_AT_SOURCE,
                )
            ),
        ]
        if filters.date_from is not None:
            orphan_deleted_clauses.append(deleted_ts_expr >= filters.date_from)
        if filters.date_to is not None:
            orphan_deleted_clauses.append(deleted_ts_expr <= filters.date_to)

        orphan_stmt = (
            select(Review, LocationSource.provider, Location.id, Location.name, deleted_ts_expr)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*orphan_deleted_clauses)
        )

        async with self.session_factory() as session:
            hist_rows = (await session.execute(hist_stmt)).all()
            orphan_rows = (await session.execute(orphan_stmt)).all()

        events: list[RatingChangeItem] = []
        upgrades_count = 0
        downgrades_count = 0
        text_only_edits_count = 0
        deleted_count = 0
        rating_deltas: list[int] = []

        for entry, review, prov, loc_id, loc_name in hist_rows:
            change_kind: RatingChangeType | None = None
            delta: int | None = None

            if entry.change_type == ReviewChangeType.DELETED_AT_SOURCE:
                change_kind = "deleted"
                deleted_count += 1
            elif (
                entry.old_rating is not None
                and entry.new_rating is not None
                and entry.new_rating != entry.old_rating
            ):
                delta = entry.new_rating - entry.old_rating
                rating_deltas.append(delta)
                if delta > 0:
                    change_kind = "upgrade"
                    upgrades_count += 1
                else:
                    change_kind = "downgrade"
                    downgrades_count += 1
            elif "text" in (entry.changed_fields or []) or entry.old_text != entry.new_text:
                change_kind = "text_edit"
                text_only_edits_count += 1

            if change_kind is None:
                continue

            has_reply = bool(
                review.official_reply and str(review.official_reply.get("text") or "").strip()
            )
            events.append(
                RatingChangeItem(
                    review_id=review.id,
                    provider=prov,
                    location_id=loc_id,
                    location_name=loc_name,
                    author_name=review.author_name,
                    change_type=change_kind,
                    old_rating=entry.old_rating,
                    new_rating=entry.new_rating,
                    rating_delta=delta,
                    changed_at=entry.recorded_at,
                    has_official_reply=has_reply,
                    text_snippet=_snippet(entry.new_text or entry.old_text or review.text),
                )
            )

        for review, prov, loc_id, loc_name, deleted_ts in orphan_rows:
            deleted_count += 1
            has_reply = bool(
                review.official_reply and str(review.official_reply.get("text") or "").strip()
            )
            events.append(
                RatingChangeItem(
                    review_id=review.id,
                    provider=prov,
                    location_id=loc_id,
                    location_name=loc_name,
                    author_name=review.author_name,
                    change_type="deleted",
                    old_rating=review.rating,
                    new_rating=None,
                    rating_delta=None,
                    changed_at=deleted_ts,
                    has_official_reply=has_reply,
                    text_snippet=_snippet(review.text),
                )
            )

        events.sort(key=lambda item: item.changed_at, reverse=True)

        if direction == "all":
            filtered_events = events
        else:
            filtered_events = [item for item in events if item.change_type == direction]

        total = len(filtered_events)
        paged_items = filtered_events[offset : offset + limit]
        avg_delta = (
            round(sum(rating_deltas) / len(rating_deltas), 2) if rating_deltas else None
        )

        return RatingChangesResponse(
            direction=direction,
            total=total,
            limit=limit,
            offset=offset,
            summary=RatingChangesSummary(
                upgrades_count=upgrades_count,
                downgrades_count=downgrades_count,
                text_only_edits_count=text_only_edits_count,
                deleted_count=deleted_count,
                avg_rating_delta=avg_delta,
            ),
            items=paged_items,
        )

    async def get_attention_queue(
        self,
        filters: AnalyticsFilterParams,
        *,
        max_rating: int = 3,
        unanswered_only: bool = True,
        sort_by: AttentionSortBy = "priority",
        limit: int = 50,
        offset: int = 0,
    ) -> AttentionQueueResponse:
        """Return a prioritized queue of problematic reviews with wait/overdue hours."""
        where_clauses = self._query_service.build_filter_clauses(
            filters.to_review_filter_params(is_deleted="active")
        )
        where_clauses.append(Review.rating <= max_rating)
        if unanswered_only:
            where_clauses.append(~HAS_REPLY_EXPR)

        now_utc = datetime.now(UTC)
        wait_hours_expr = func.greatest(
            0.0,
            func.extract("epoch", now_utc - EFFECTIVE_DATE_EXPR) / 3600.0,
        )

        summary_stmt = (
            select(
                func.count(Review.id).label("total_attention"),
                func.count(Review.id).filter(Review.rating == 1).label("critical_1_star"),
                func.avg(wait_hours_expr).label("avg_wait_hours"),
            )
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
        )

        by_prov_stmt = (
            select(LocationSource.provider, func.count(Review.id))
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .group_by(LocationSource.provider)
        )

        by_loc_stmt = (
            select(Location.name, func.count(Review.id))
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .group_by(Location.id, Location.name)
            .order_by(func.count(Review.id).desc())
        )

        if sort_by == "priority":
            order_by = [
                Review.rating.asc(),
                EFFECTIVE_DATE_EXPR.desc(),
                Review.id.desc(),
            ]
        elif sort_by == "newest":
            order_by = [EFFECTIVE_DATE_EXPR.desc(), Review.id.desc()]
        else:
            order_by = [EFFECTIVE_DATE_EXPR.asc(), Review.id.asc()]

        items_stmt = (
            select(
                Review,
                LocationSource.provider,
                Location.id,
                Location.name,
                Organization.name,
                EFFECTIVE_DATE_EXPR.label("eff_dt"),
            )
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .order_by(*order_by)
            .limit(limit)
            .offset(offset)
        )

        async with self.session_factory() as session:
            summary_row = (await session.execute(summary_stmt)).one()
            prov_rows = (await session.execute(by_prov_stmt)).all()
            loc_rows = (await session.execute(by_loc_stmt)).all()
            item_rows = (await session.execute(items_stmt)).all()

        by_provider = {
            (p.value if isinstance(p, ProviderType) else str(p)): int(cnt)
            for p, cnt in prov_rows
        }
        by_location: dict[str, int] = {}
        for loc_name, cnt in loc_rows:
            by_location[str(loc_name)] = by_location.get(str(loc_name), 0) + int(cnt)

        items: list[AttentionQueueItem] = []
        for review, prov, loc_id, loc_name, org_name, eff_dt in item_rows:
            eff_utc = (
                eff_dt.replace(tzinfo=UTC)
                if eff_dt.tzinfo is None
                else eff_dt.astimezone(UTC)
            )
            overdue_hours = round(max(0.0, (now_utc - eff_utc).total_seconds() / 3600.0), 2)
            items.append(
                AttentionQueueItem(
                    review_id=review.id,
                    provider=prov,
                    location_id=loc_id,
                    location_name=loc_name,
                    organization_name=org_name,
                    rating=review.rating,
                    published_at=review.published_at,
                    author_name=review.author_name,
                    text=review.text,
                    has_photos=bool(review.photos),
                    overdue_hours=overdue_hours,
                    overdue_days=round(overdue_hours / 24.0, 2),
                )
            )

        return AttentionQueueResponse(
            max_rating=max_rating,
            unanswered_only=unanswered_only,
            sort_by=sort_by,
            limit=limit,
            offset=offset,
            summary=AttentionQueueSummary(
                total_attention=int(summary_row.total_attention or 0),
                critical_1_star_count=int(summary_row.critical_1_star or 0),
                avg_wait_hours=(
                    round(float(summary_row.avg_wait_hours), 2)
                    if summary_row.avg_wait_hours is not None
                    else None
                ),
                by_provider=by_provider,
                by_location=by_location,
            ),
            items=items,
        )

    async def get_keyword_sentiment(
        self,
        filters: AnalyticsFilterParams,
        *,
        keywords: list[str],
        search_in_replies: bool = False,
    ) -> KeywordSentimentResponse:
        """Analyze mention volume and rating sentiment for up to 20 keywords."""
        cleaned_keywords: list[str] = []
        seen_lower: set[str] = set()
        for raw_kw in keywords:
            kw = raw_kw.strip()
            if not kw:
                continue
            low = kw.lower()
            if low not in seen_lower:
                seen_lower.add(low)
                cleaned_keywords.append(kw)

        if not cleaned_keywords:
            raise ValueError("At least one non-empty keyword must be provided.")
        if len(cleaned_keywords) > 20:
            raise ValueError("At most 20 keywords can be analyzed in a single request.")

        where_clauses = self._query_service.build_filter_clauses(
            filters.to_review_filter_params(is_deleted="active")
        )

        async with self.session_factory() as session:
            total_stmt = (
                select(func.count(Review.id))
                .select_from(Review)
                .join(LocationSource, Review.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .join(Organization, Location.organization_id == Organization.id)
                .where(*where_clauses)
            )
            total_reviews = int((await session.execute(total_stmt)).scalar_one())

            items: list[KeywordSentimentItem] = []
            for kw in cleaned_keywords:
                text_match = and_(Review.text.is_not(None), ilike_contains(Review.text, kw))
                if search_in_replies:
                    reply_match = and_(
                        Review.official_reply.is_not(None),
                        Review.official_reply["text"].astext.is_not(None),
                        ilike_contains(Review.official_reply["text"].astext, kw),
                    )
                    kw_clause: ColumnElement[bool] = or_(text_match, reply_match)
                else:
                    kw_clause = text_match

                kw_stmt = (
                    select(
                        func.count(Review.id).label("mentions_count"),
                        func.avg(Review.rating).label("avg_rating"),
                        func.count(Review.id).filter(Review.rating >= 4).label("positive_count"),
                        func.count(Review.id).filter(Review.rating == 3).label("neutral_count"),
                        func.count(Review.id).filter(Review.rating <= 2).label("negative_count"),
                    )
                    .select_from(Review)
                    .join(LocationSource, Review.location_source_id == LocationSource.id)
                    .join(Location, LocationSource.location_id == Location.id)
                    .join(Organization, Location.organization_id == Organization.id)
                    .where(*where_clauses, kw_clause)
                )
                kw_row = (await session.execute(kw_stmt)).one()

                mentions = int(kw_row.mentions_count or 0)
                neg_cnt = int(kw_row.negative_count or 0)
                sample_snippets: list[str] = []
                if neg_cnt > 0:
                    snip_stmt = (
                        select(Review.text)
                        .select_from(Review)
                        .join(LocationSource, Review.location_source_id == LocationSource.id)
                        .join(Location, LocationSource.location_id == Location.id)
                        .join(Organization, Location.organization_id == Organization.id)
                        .where(
                            *where_clauses,
                            kw_clause,
                            Review.rating <= 2,
                            Review.text.is_not(None),
                        )
                        .order_by(
                            Review.rating.asc(),
                            Review.published_at.desc().nulls_last(),
                            Review.id.desc(),
                        )
                        .limit(2)
                    )
                    raw_snips = (await session.execute(snip_stmt)).scalars().all()
                    sample_snippets = [
                        s for raw in raw_snips if (s := _snippet(raw, max_len=160)) is not None
                    ]

                items.append(
                    KeywordSentimentItem(
                        keyword=kw,
                        mentions_count=mentions,
                        share_of_reviews_pct=_pct(mentions, total_reviews),
                        avg_rating=round(float(kw_row.avg_rating), 2)
                        if kw_row.avg_rating is not None
                        else None,
                        positive_count=int(kw_row.positive_count or 0),
                        neutral_count=int(kw_row.neutral_count or 0),
                        negative_count=neg_cnt,
                        negative_share_pct=_pct(neg_cnt, mentions),
                        sample_negative_snippets=sample_snippets,
                    )
                )

        return KeywordSentimentResponse(
            total_reviews_in_slice=total_reviews,
            search_in_replies=search_in_replies,
            items=items,
        )

    def _pivot_dimension_spec(
        self,
        dim: PivotDimension,
    ) -> tuple[ColumnElement[Any], list[ColumnElement[Any]]]:
        utc_ts = func.timezone("UTC", EFFECTIVE_DATE_EXPR)
        if dim == "provider":
            return LocationSource.provider, [LocationSource.provider]
        if dim == "location":
            return Location.name, [Location.id, Location.name]
        if dim == "organization":
            return Organization.name, [Organization.id, Organization.name]
        if dim == "rating":
            return Review.rating, [Review.rating]
        if dim == "month":
            expr = func.to_char(func.date_trunc("month", utc_ts), "YYYY-MM")
            return expr, [expr]
        if dim == "week":
            expr = func.to_char(func.date_trunc("week", utc_ts), "YYYY-MM-DD")
            return expr, [expr]
        if dim == "day_of_week":
            expr = func.extract("isodow", utc_ts).cast(Integer)
            return expr, [expr]
        if dim == "has_reply":
            return HAS_REPLY_EXPR, [HAS_REPLY_EXPR]
        if dim == "has_photos":
            return HAS_PHOTOS_EXPR, [HAS_PHOTOS_EXPR]
        if dim == "source_subprovider":
            expr = func.coalesce(func.lower(SUBPROVIDER_EXPR), "unknown")
            return expr, [expr]
        raise ValueError(f"Unsupported pivot dimension: {dim}")

    async def get_pivot(self, request: AnalyticsPivotRequest) -> AnalyticsPivotResponse:
        """Build a multi-dimensional pivot table over an optional boolean DSL slice."""
        where_clauses: list[ColumnElement[bool]] = []
        if request.filter is not None:
            compiled = self._query_service.compile_group(request.filter)
            if compiled is not None:
                where_clauses.append(compiled)
        if not request.include_deleted and (
            request.filter is None or not tree_references_field(request.filter, "is_deleted")
        ):
            where_clauses.append(Review.is_deleted_at_source.is_(False))

        overall_stmt = (
            select(
                func.count(Review.id).label("total"),
                func.avg(Review.rating).label("avg_rating"),
                func.count(Review.id).filter(HAS_REPLY_EXPR).label("reply_count"),
                func.count(Review.id).filter(Review.rating <= 3).label("negative_count"),
            )
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
        )

        dim_selects: list[Any] = []
        group_cols: list[Any] = []
        for idx, dim in enumerate(request.group_by):
            sel_expr, grp_exprs = self._pivot_dimension_spec(dim)
            dim_selects.append(sel_expr.label(f"dim_{idx}"))
            group_cols.extend(grp_exprs)

        pivot_stmt = (
            select(
                *dim_selects,
                func.count(Review.id).label("reviews_count"),
                func.avg(Review.rating).label("avg_rating"),
                func.count(Review.id).filter(Review.rating <= 3).label("negative_count"),
                func.count(Review.id).filter(HAS_REPLY_EXPR).label("reply_count"),
                _MEDIAN_REPLY_HOURS_EXPR.label("median_reply_hours"),
            )
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .group_by(*group_cols)
        )

        async with self.session_factory() as session:
            overall_row = (await session.execute(overall_stmt)).one()
            raw_buckets = (await session.execute(pivot_stmt)).all()

        total_reviews = int(overall_row.total or 0)
        overall_reply_cnt = int(overall_row.reply_count or 0)
        overall_neg_cnt = int(overall_row.negative_count or 0)

        sortable_buckets: list[tuple[tuple[Any, ...], PivotBucket]] = []
        for row in raw_buckets:
            cnt = int(row.reviews_count or 0)
            neg_cnt = int(row.negative_count or 0)
            reply_cnt = int(row.reply_count or 0)

            dimensions: dict[str, Any] = {}
            raw_sort_dims: list[Any] = []
            for idx, dim in enumerate(request.group_by):
                raw_val = getattr(row, f"dim_{idx}")
                raw_sort_dims.append(raw_val)
                if dim == "provider" and isinstance(raw_val, ProviderType):
                    dimensions[dim] = raw_val.value
                elif dim == "day_of_week" and raw_val is not None:
                    iso_day = int(raw_val)
                    dimensions[dim] = _DAY_OF_WEEK_LABELS.get(iso_day, str(iso_day))
                else:
                    dimensions[dim] = raw_val

            avg_rating = round(float(row.avg_rating), 2) if row.avg_rating is not None else None
            neg_share = _pct(neg_cnt, cnt)
            reply_rate = _pct(reply_cnt, cnt)
            median_hours = (
                round(float(row.median_reply_hours), 2)
                if row.median_reply_hours is not None
                else None
            )

            bucket = PivotBucket(
                dimensions=dimensions,
                reviews_count=cnt,
                share_pct=_pct(cnt, total_reviews),
                avg_rating=avg_rating,
                negative_share_pct=neg_share,
                reply_rate_pct=reply_rate,
                median_reply_time_hours=median_hours,
            )

            dim_sort_key = tuple(str(v) if v is not None else "" for v in raw_sort_dims)
            if request.sort_by == "reviews_count":
                metric_key: Any = cnt
            elif request.sort_by == "avg_rating":
                metric_key = avg_rating if avg_rating is not None else -1.0
            elif request.sort_by == "negative_share_pct":
                metric_key = neg_share
            elif request.sort_by == "reply_rate_pct":
                metric_key = reply_rate
            else:
                metric_key = tuple(
                    (0, int(v)) if dim == "day_of_week" and v is not None else (1, str(v or ""))
                    for dim, v in zip(request.group_by, raw_sort_dims, strict=True)
                )

            sortable_buckets.append(((metric_key, dim_sort_key), bucket))

        reverse = request.sort_order == "desc"
        sortable_buckets.sort(key=lambda pair: pair[0], reverse=reverse)
        limited_buckets = [bucket for _, bucket in sortable_buckets[: request.limit]]

        return AnalyticsPivotResponse(
            group_by=request.group_by,
            total_matching_reviews=total_reviews,
            overall_avg_rating=(
                round(float(overall_row.avg_rating), 2)
                if overall_row.avg_rating is not None
                else None
            ),
            overall_reply_rate_pct=_pct(overall_reply_cnt, total_reviews),
            overall_negative_share_pct=_pct(overall_neg_cnt, total_reviews),
            buckets=limited_buckets,
        )
