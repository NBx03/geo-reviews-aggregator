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
