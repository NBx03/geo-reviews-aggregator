"""Analytics service for business insights and organization-level comparisons."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reviews_agg.db.models import LocationSource, ProviderType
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
from reviews_agg.services.rating import calculate_weighted_rating


def _parse_source_metadata(source: LocationSource) -> SourceMetadata | None:
    if not source.source_metadata:
        return None
    try:
        return SourceMetadata.model_validate(source.source_metadata)
    except Exception:
        return None


def _extract_average_check_rub(sources: list[LocationSource]) -> int | None:
    for source in sources:
        meta = _parse_source_metadata(source)
        if meta is not None and meta.average_check_rub is not None:
            return meta.average_check_rub
    return None


def _format_branch_label(row: BranchComparisonRow) -> str:
    if row.address and row.address not in row.location_name:
        return f"{row.location_name} ({row.address})"
    return row.location_name


class AnalyticsService:
    """Read-only analytical aggregations for single locations and multi-branch networks."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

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
