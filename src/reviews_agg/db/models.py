"""ORM models and database enums for reviews aggregation."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from reviews_agg.db.base import Base


class ProviderType(StrEnum):
    """Supported map review platforms."""

    TWOGIS = "2gis"
    GOOGLE = "google"
    YANDEX = "yandex"


class SyncStatus(StrEnum):
    """Outcome status of a synchronization run."""

    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


class SyncMode(StrEnum):
    """Synchronization strategy."""

    DELTA = "delta"
    FULL = "full"


class ReviewChangeType(StrEnum):
    """Change classification for review audit history."""

    UPDATED = "updated"
    DELETED_AT_SOURCE = "deleted_at_source"
    RESTORED_AT_SOURCE = "restored_at_source"


def _str_enum(enum_cls: type[StrEnum], name: str) -> SAEnum:
    """Create a non-native VARCHAR+CHECK SQLAlchemy Enum bound to enum string values."""
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        length=32,
        values_callable=lambda obj: [e.value for e in obj],
    )


class Organization(Base):
    """Top-level business entity owning one or more physical locations."""

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    locations: Mapped[list["Location"]] = relationship(
        back_populates="organization",
        cascade="all, delete-orphan",
    )


class Location(Base):
    """Physical branch/location belonging to an organization."""

    __tablename__ = "locations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    weighted_rating: Mapped[Decimal | None] = mapped_column(Numeric(3, 2), nullable=True)
    total_ratings_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    total_reviews_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    validation_warnings: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    organization: Mapped["Organization"] = relationship(back_populates="locations")
    sources: Mapped[list["LocationSource"]] = relationship(
        back_populates="location",
        cascade="all, delete-orphan",
    )


class LocationSource(Base):
    """Link between a location and its listing on a specific map provider."""

    __tablename__ = "location_sources"
    __table_args__ = (
        UniqueConstraint("location_id", "provider", name="uq_location_source_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    location_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("locations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    provider: Mapped[ProviderType] = mapped_column(
        _str_enum(ProviderType, "provider_type"),
        nullable=False,
    )
    raw_url: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_place_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    parsed_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    rating: Mapped[Decimal | None] = mapped_column(Numeric(3, 2), nullable=True)
    ratings_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reviews_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_sync_status: Mapped[SyncStatus | None] = mapped_column(
        _str_enum(SyncStatus, "sync_status"),
        nullable=True,
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    rating_breakdown: Mapped[dict[str, int]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    source_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    backfill_offset: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    backfill_completed: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=sa_text("false"),
        nullable=False,
    )
    backfill_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    location: Mapped["Location"] = relationship(back_populates="sources")
    reviews: Mapped[list["Review"]] = relationship(
        back_populates="location_source",
        cascade="all, delete-orphan",
    )
    sync_runs: Mapped[list["SyncRun"]] = relationship(
        back_populates="location_source",
        cascade="all, delete-orphan",
    )
    snapshots: Mapped[list["SourceSnapshot"]] = relationship(
        back_populates="location_source",
        cascade="all, delete-orphan",
    )
    review_history: Mapped[list["ReviewHistory"]] = relationship(
        back_populates="location_source",
        cascade="all, delete-orphan",
    )


class Review(Base):
    """User review collected from a specific location source."""

    __tablename__ = "reviews"
    __table_args__ = (
        CheckConstraint("rating >= 1 AND rating <= 5", name="ck_reviews_rating_range"),
        UniqueConstraint(
            "location_source_id",
            "external_review_id",
            name="uq_reviews_source_external_id",
        ),
        Index(
            "ix_reviews_source_published_at",
            "location_source_id",
            sa_text("published_at DESC"),
        ),
        Index(
            "ix_reviews_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
        Index(
            "ix_reviews_source_deleted_rating_pub",
            "location_source_id",
            "is_deleted_at_source",
            "rating",
            sa_text("published_at DESC"),
        ),
        Index(
            "ix_reviews_deleted_pub",
            "is_deleted_at_source",
            sa_text("published_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    location_source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("location_sources.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    external_review_id: Mapped[str] = mapped_column(String(255), nullable=False)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    edited_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    photos: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    official_reply: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    raw_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    is_deleted_at_source: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=sa_text("false"),
        nullable=False,
    )
    deleted_at_source_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    location_source: Mapped["LocationSource"] = relationship(back_populates="reviews")
    history: Mapped[list["ReviewHistory"]] = relationship(
        back_populates="review",
        cascade="all, delete-orphan",
    )


class SyncRun(Base):
    """Execution log entry for a single source synchronization attempt."""

    __tablename__ = "sync_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    location_source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("location_sources.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    mode: Mapped[SyncMode] = mapped_column(
        _str_enum(SyncMode, "sync_mode"),
        default=SyncMode.DELTA,
        server_default=SyncMode.DELTA.value,
        nullable=False,
    )
    status: Mapped[SyncStatus] = mapped_column(
        _str_enum(SyncStatus, "sync_status"),
        nullable=False,
    )
    fetched_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    inserted_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    updated_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    deleted_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    pages_processed: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    location_source: Mapped["LocationSource"] = relationship(back_populates="sync_runs")


class SourceSnapshot(Base):
    """Append-only snapshot of a location source state captured during a sync run."""

    __tablename__ = "source_snapshots"
    __table_args__ = (
        Index(
            "ix_source_snapshots_source_captured_at",
            "location_source_id",
            sa_text("captured_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    location_source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("location_sources.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    sync_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sync_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    rating: Mapped[Decimal | None] = mapped_column(Numeric(3, 2), nullable=True)
    ratings_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reviews_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rating_breakdown: Mapped[dict[str, int]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    average_check_rub: Mapped[int | None] = mapped_column(Integer, nullable=True)
    facts_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    location_source: Mapped["LocationSource"] = relationship(back_populates="snapshots")


class ReviewHistory(Base):
    """Append-only change and deletion audit log for user reviews."""

    __tablename__ = "review_history"
    __table_args__ = (
        Index(
            "ix_review_history_review_recorded",
            "review_id",
            sa_text("recorded_at DESC"),
        ),
        Index(
            "ix_review_history_source_recorded",
            "location_source_id",
            sa_text("recorded_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    review_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reviews.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    location_source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("location_sources.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    external_review_id: Mapped[str] = mapped_column(String(255), nullable=False)
    change_type: Mapped[ReviewChangeType] = mapped_column(
        _str_enum(ReviewChangeType, "review_change_type"),
        nullable=False,
    )
    changed_fields: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    old_rating: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    new_rating: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    old_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    old_official_reply: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    new_official_reply: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    review: Mapped["Review"] = relationship(back_populates="history")
    location_source: Mapped["LocationSource"] = relationship(back_populates="review_history")
