"""Domain Pydantic v2 schemas for normalized reviews, summaries, and sync reports."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from reviews_agg.db.models import ProviderType, SyncStatus


class ReviewPhoto(BaseModel):
    """Photo attached to a review."""

    model_config = ConfigDict(from_attributes=True)

    url: str
    preview_url: str | None = None


class AuthorMeta(BaseModel):
    """Normalized metadata about the review author."""

    model_config = ConfigDict(from_attributes=True)

    level: str | None = None
    badges: list[str] = Field(default_factory=list)
    reviews_count: int | None = None
    source_platform: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class OfficialReply(BaseModel):
    """Official business representative reply to a review."""

    model_config = ConfigDict(from_attributes=True)

    text: str
    replied_at: datetime | None = None
    author_name: str | None = None


class NormalizedReview(BaseModel):
    """Platform-agnostic representation of a single user review."""

    model_config = ConfigDict(from_attributes=True)

    external_review_id: str
    rating: int = Field(ge=1, le=5)
    text: str | None = None
    published_at: datetime | None = None
    edited_at: datetime | None = None
    author_name: str | None = None
    author_avatar_url: str | None = None
    author_meta: AuthorMeta = Field(default_factory=AuthorMeta)
    photos: list[ReviewPhoto] = Field(default_factory=list)
    official_reply: OfficialReply | None = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class ReviewFact(BaseModel):
    """Topic or aspect highlighted in user reviews."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    positive_count: int = 0
    negative_count: int = 0
    total_count: int = 0
    sentiment: str | None = None


class SourceMetadata(BaseModel):
    """Structured extended metadata extracted for a location source."""

    model_config = ConfigDict(from_attributes=True)

    external_org_id: str | None = None
    org_name: str | None = None
    branch_count: int | None = None
    average_check_rub: int | None = None
    average_check_text: str | None = None
    rubrics: list[str] = Field(default_factory=list)
    schedule_summary: str | None = None
    attributes: list[str] = Field(default_factory=list)
    ai_summary: str | None = None
    facts: list[ReviewFact] = Field(default_factory=list)
    emojis: dict[str, int] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)


class BranchCandidate(BaseModel):
    """Discovered sibling branch belonging to the same organization on a map platform."""

    model_config = ConfigDict(from_attributes=True)

    provider: ProviderType
    external_place_id: str
    external_org_id: str | None = None
    name: str
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rating: Decimal | None = None
    reviews_count: int | None = None
    canonical_url: str


class NormalizedSummary(BaseModel):
    """Platform-agnostic card summary for a location source."""

    model_config = ConfigDict(from_attributes=True)

    provider: ProviderType
    external_place_id: str
    canonical_url: str | None = None
    rating: Decimal | None = None
    ratings_count: int | None = None
    reviews_count: int | None = None
    parsed_address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rating_breakdown: dict[str, int] = Field(default_factory=dict)
    metadata: SourceMetadata = Field(default_factory=SourceMetadata)


class ProviderFetchResult(BaseModel):
    """Combined summary and reviews payload returned by a provider."""

    summary: NormalizedSummary
    reviews: list[NormalizedReview] = Field(default_factory=list)


class GeoWarning(BaseModel):
    """Warning emitted when provider coordinates diverge beyond a threshold."""

    model_config = ConfigDict(from_attributes=True)

    code: str = "GEO_MISMATCH"
    provider_a: ProviderType
    provider_b: ProviderType
    distance_meters: float
    threshold_meters: float
    message: str


class SourceSyncReport(BaseModel):
    """Sync outcome report for a single location source."""

    model_config = ConfigDict(from_attributes=True)

    provider: ProviderType
    status: SyncStatus
    rating: Decimal | None = None
    ratings_count: int | None = None
    reviews_count: int | None = None
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    pages_processed: int = 0
    backfill_completed: bool | None = None
    backfill_offset: int | None = None
    stop_reason: str | None = None
    duration_ms: int = 0
    error_code: str | None = None
    error_message: str | None = None


class LocationSyncReport(BaseModel):
    """Aggregated sync outcome report across all sources of a location."""

    model_config = ConfigDict(from_attributes=True)

    location_id: UUID
    overall_status: SyncStatus
    weighted_rating: Decimal | None = None
    total_ratings_count: int = 0
    total_reviews_count: int = 0
    warnings: list[GeoWarning] = Field(default_factory=list)
    sources: list[SourceSyncReport] = Field(default_factory=list)


class SnapshotDelta(BaseModel):
    """Delta metrics between the previous and latest snapshots of a source."""

    model_config = ConfigDict(from_attributes=True)

    previous_captured_at: datetime | None = None
    latest_captured_at: datetime | None = None
    rating_delta: Decimal | None = None
    ratings_count_delta: int | None = None
    reviews_count_delta: int | None = None
    snapshots_total: int = 0


class RatingBar(BaseModel):
    """Single star bucket in a rating distribution histogram."""

    model_config = ConfigDict(from_attributes=True)

    stars: int = Field(ge=1, le=5)
    count: int = 0
    share_percent: float = 0.0


class AttentionReviewItem(BaseModel):
    """Unanswered negative review requiring business attention."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider: ProviderType
    rating: int = Field(ge=1, le=5)
    text: str | None = None
    author_name: str | None = None
    published_at: datetime | None = None


class ReviewHistoryItem(BaseModel):
    """Recent review mutation or deletion audit entry."""

    model_config = ConfigDict(from_attributes=True)

    external_review_id: str
    provider: ProviderType
    change_type: str
    changed_fields: list[str] = Field(default_factory=list)
    old_rating: int | None = None
    new_rating: int | None = None
    recorded_at: datetime


class SourceComparisonRow(BaseModel):
    """Per-provider breakdown row inside LocationInsights."""

    model_config = ConfigDict(from_attributes=True)

    provider: ProviderType
    rating: Decimal | None = None
    ratings_count: int | None = None
    reviews_count: int | None = None
    average_check_rub: int | None = None
    average_check_text: str | None = None
    sub_ratings_avg: dict[str, float] = Field(default_factory=dict)
    limited_view: bool = False
    limited_view_reason: str | None = None
    history_capped: bool = False
    history_cap_limit: int | None = None
    backfill_completed: bool = False
    backfill_offset: int = 0
    has_cursor: bool = False
    last_sync_status: str | None = None
    last_synced_at: datetime | None = None


class LocationInsights(BaseModel):
    """Aggregated business insights and operational telemetry for a location."""

    model_config = ConfigDict(from_attributes=True)

    organization_name: str
    location_id: UUID
    location_name: str
    address: str | None = None
    weighted_rating: Decimal | None = None
    total_ratings_count: int = 0
    total_reviews_count: int = 0
    validation_warnings: list[GeoWarning] = Field(default_factory=list)
    average_check_rub: int | None = None
    average_check_text: str | None = None
    rubrics: list[str] = Field(default_factory=list)
    schedule_summary: str | None = None
    branch_count_at_source: int | None = None
    ai_summary: str | None = None
    rating_distribution: list[RatingBar] = Field(default_factory=list)
    rating_breakdown_providers: list[ProviderType] = Field(default_factory=list)
    rating_breakdown_total: int = 0
    facts: list[ReviewFact] = Field(default_factory=list)
    emojis: dict[str, int] = Field(default_factory=dict)
    dynamics: dict[ProviderType, SnapshotDelta] = Field(default_factory=dict)
    unanswered_negative_count: int = 0
    attention_reviews: list[AttentionReviewItem] = Field(default_factory=list)
    deleted_reviews_count: int = 0
    recent_history: list[ReviewHistoryItem] = Field(default_factory=list)
    backfill_status: dict[ProviderType, dict[str, Any]] = Field(default_factory=dict)
    sources: list[SourceComparisonRow] = Field(default_factory=list)


class BranchComparisonRow(BaseModel):
    """Single branch row in an organization-wide comparison summary."""

    model_config = ConfigDict(from_attributes=True)

    location_id: UUID
    location_name: str
    address: str | None = None
    weighted_rating: Decimal | None = None
    total_ratings_count: int = 0
    total_reviews_count: int = 0
    average_check_rub: int | None = None
    unanswered_negative_count: int = 0
    providers: list[ProviderType] = Field(default_factory=list)
    warnings_count: int = 0
    is_synced: bool = True


class OrganizationSummary(BaseModel):
    """Network-wide aggregated summary across all branches of an organization."""

    model_config = ConfigDict(from_attributes=True)

    organization_id: UUID
    organization_name: str
    branches_count: int
    network_weighted_rating: Decimal | None = None
    network_total_ratings_count: int = 0
    network_total_reviews_count: int = 0
    average_check_min_rub: int | None = None
    average_check_max_rub: int | None = None
    total_unanswered_negative_count: int = 0
    best_branch_name: str | None = None
    worst_branch_name: str | None = None
    branches: list[BranchComparisonRow] = Field(default_factory=list)
