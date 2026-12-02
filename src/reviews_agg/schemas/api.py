"""Pydantic v2 request and response schemas for the HTTP API and query service."""

import math
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from reviews_agg.db.models import ProviderType, SyncMode, SyncStatus
from reviews_agg.schemas.domain import (
    BranchCandidate,
    GeoWarning,
    LocationSyncReport,
    OfficialReply,
    ReviewPhoto,
)

ReviewSortField = Literal[
    "published_at",
    "updated_at",
    "rating",
    "text_length",
    "official_reply_at",
    "first_seen_at",
]
SortOrder = Literal["desc", "asc"]
DeletedFilterMode = Literal["active", "deleted", "all"]
ExportFormat = Literal["csv", "xlsx", "json", "jsonl"]

DSLField = Literal[
    "provider",
    "rating",
    "org_name",
    "location_id",
    "text",
    "author_name",
    "published_at",
    "has_reply",
    "has_photos",
    "has_text",
    "is_deleted",
    "source_subprovider",
    "text_length",
    "day_of_week",
    "reply_time_hours",
]
DSLOperator = Literal[
    "eq",
    "ne",
    "in",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "not_contains",
    "is_null",
]

MAX_DSL_DEPTH = 4
MAX_DSL_NODES = 30
MAX_PG_INT32 = 2_147_483_647

_STRING_DSL_FIELDS = {"provider", "org_name", "text", "author_name", "source_subprovider"}
_ORDERED_DSL_FIELDS = {
    "rating",
    "published_at",
    "text_length",
    "day_of_week",
    "reply_time_hours",
}
_BOOLEAN_DSL_FIELDS = {"has_reply", "has_photos", "has_text", "is_deleted"}
_NULLABLE_DSL_FIELDS = {"text", "author_name", "published_at", "source_subprovider"}


def _parse_bound_datetime(value: Any, *, is_upper: bool) -> datetime | None:
    """Parse date or datetime into a UTC-aware datetime boundary."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, date):
        if is_upper:
            return datetime(value.year, value.month, value.day, 23, 59, 59, 999999, tzinfo=UTC)
        return datetime(value.year, value.month, value.day, 0, 0, 0, 0, tzinfo=UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # Pure YYYY-MM-DD without time component maps to start/end of UTC day.
        if len(raw) == 10 and "T" not in raw and " " not in raw:
            parsed_date = date.fromisoformat(raw)
            if is_upper:
                return datetime(
                    parsed_date.year,
                    parsed_date.month,
                    parsed_date.day,
                    23,
                    59,
                    59,
                    999999,
                    tzinfo=UTC,
                )
            return datetime(
                parsed_date.year,
                parsed_date.month,
                parsed_date.day,
                0,
                0,
                0,
                0,
                tzinfo=UTC,
            )
        parsed_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return (
            parsed_dt.replace(tzinfo=UTC)
            if parsed_dt.tzinfo is None
            else parsed_dt.astimezone(UTC)
        )
    raise ValueError(f"Invalid date or datetime value: {value!r}")


def _parse_from_dt(value: Any) -> datetime | None:
    return _parse_bound_datetime(value, is_upper=False)


def _parse_to_dt(value: Any) -> datetime | None:
    return _parse_bound_datetime(value, is_upper=True)


FromDateTime = Annotated[datetime | None, BeforeValidator(_parse_from_dt)]
ToDateTime = Annotated[datetime | None, BeforeValidator(_parse_to_dt)]


class ErrorResponse(BaseModel):
    """Standardized API error payload."""

    error_code: str = Field(description="Machine-readable error code.", examples=["NOT_FOUND"])
    detail: Any = Field(
        description="Human-readable error explanation.",
        examples=["Location was not found."],
    )


class HealthResponse(BaseModel):
    """Lightweight service health response."""

    status: Literal["ok", "degraded"] = Field(description="Overall health status.")
    database: Literal["ok", "error"] = Field(description="PostgreSQL connectivity status.")
    alembic_revision: str | None = Field(
        default=None,
        description="Active Alembic migration revision.",
        examples=["c94e6513edf6"],
    )


class DoctorCheckItem(BaseModel):
    """Single diagnostic check result inside the doctor endpoint."""

    name: str = Field(description="Diagnostic check name.")
    status: Literal["ok", "warn", "fail"] = Field(description="Check status.")
    details: str = Field(description="Sanitized diagnostic details without secrets.")


class DoctorResponse(BaseModel):
    """Detailed environment diagnostics without leaking credentials."""

    status: Literal["ok", "warn", "fail"] = Field(description="Aggregated diagnostic status.")
    database: Literal["ok", "error"] = Field(description="PostgreSQL connectivity status.")
    alembic_revision: str | None = Field(default=None, description="Current Alembic revision.")
    records: dict[str, int] = Field(
        default_factory=dict,
        description="Row counts for core entities.",
        examples=[{"organizations": 4, "locations": 12, "location_sources": 24, "reviews": 1800}],
    )
    twogis_api_key_status: str = Field(description="2GIS API key configuration status.")
    google_auth_status: str = Field(description="Google persistent profile authentication status.")
    yandex_profile_status: str = Field(description="Yandex persistent profile cookie status.")
    checks: list[DoctorCheckItem] = Field(default_factory=list)


class ReviewFilterParams(BaseModel):
    """Universal review filtering, sorting, and pagination parameters."""

    org_id: UUID | None = Field(default=None, description="Filter by organization UUID.")
    org_name: str | None = Field(
        default=None,
        description="Case-insensitive substring match on organization name.",
        examples=["Восток"],
    )
    location_ids: list[UUID] | None = Field(
        default=None,
        description="Filter by one or more location UUIDs.",
    )
    providers: list[ProviderType] | None = Field(
        default=None,
        description="Filter by map providers (2gis, google, yandex).",
        examples=[[ProviderType.TWOGIS]],
    )
    source_subprovider: str | None = Field(
        default=None,
        description="Filter by original subprovider inside author_meta (e.g. flamp, avito, tbank).",
        examples=["flamp"],
    )
    ratings: list[int] | None = Field(
        default=None,
        description="Filter by exact star ratings (1..5).",
        examples=[[3]],
    )
    min_rating: int | None = Field(default=None, ge=1, le=5, description="Minimum star rating.")
    max_rating: int | None = Field(default=None, ge=1, le=5, description="Maximum star rating.")
    date_from: FromDateTime = Field(
        default=None,
        description="Lower UTC boundary for COALESCE(published_at, updated_at, first_seen_at).",
        examples=["2026-01-01"],
    )
    date_to: ToDateTime = Field(
        default=None,
        description="Upper UTC boundary (inclusive for date-only inputs) for review date.",
        examples=["2026-12-31"],
    )
    updated_from: FromDateTime = Field(
        default=None,
        description="Lower UTC boundary for updated_at.",
    )
    updated_to: ToDateTime = Field(
        default=None,
        description="Upper UTC boundary for updated_at.",
    )
    reply_date_from: FromDateTime = Field(
        default=None,
        description="Lower UTC boundary for official_reply.replied_at.",
    )
    reply_date_to: ToDateTime = Field(
        default=None,
        description="Upper UTC boundary for official_reply.replied_at.",
    )
    q: str | None = Field(
        default=None,
        description="Case-insensitive substring search in review text.",
        examples=["доставка"],
    )
    search_in_replies: bool = Field(
        default=False,
        description="Also search `q` and `exclude_q` inside official reply text.",
    )
    exclude_q: str | None = Field(
        default=None,
        description="Exclude reviews containing this case-insensitive substring.",
        examples=["спам"],
    )
    author: str | None = Field(
        default=None,
        description="Case-insensitive substring match on author name.",
    )
    has_text: bool | None = Field(
        default=None,
        description="Filter reviews with non-empty trimmed text.",
    )
    has_photos: bool | None = Field(
        default=None,
        description="Filter reviews with attached photos.",
    )
    has_reply: bool | None = Field(
        default=None,
        description="Filter reviews with or without an official business reply.",
    )
    is_deleted: DeletedFilterMode = Field(
        default="active",
        description="Soft-delete visibility mode: active, deleted, or all.",
    )
    was_edited: bool | None = Field(
        default=None,
        description="Filter reviews that have rating/text changes recorded in review_history.",
    )
    min_text_length: int | None = Field(
        default=None,
        ge=0,
        le=MAX_PG_INT32,
        description="Minimum review text character length.",
    )
    max_text_length: int | None = Field(
        default=None,
        ge=0,
        le=MAX_PG_INT32,
        description="Maximum review text character length.",
    )
    min_reply_time_hours: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="Minimum company reply delay in hours (official_reply_at >= published_at).",
    )
    max_reply_time_hours: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="Maximum company reply delay in hours (official_reply_at >= published_at).",
    )
    days_of_week: list[int] | None = Field(
        default=None,
        description="ISO days of week (1=Monday .. 7=Sunday, UTC).",
        examples=[[6, 7]],
    )
    sub_rating_aspect: str | None = Field(
        default=None,
        description="Google sub-rating aspect name (e.g. 'Сервис', 'Еда', 'Атмосфера').",
        examples=["Сервис"],
    )
    min_sub_rating: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Minimum score for sub_rating_aspect (1..5).",
    )
    max_sub_rating: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Maximum score for sub_rating_aspect (1..5).",
    )
    sort_by: ReviewSortField = Field(
        default="published_at",
        description="Sort field.",
    )
    sort_order: SortOrder = Field(
        default="desc",
        description="Sort direction.",
    )
    limit: int = Field(default=50, ge=1, le=500, description="Page size (1..500).")
    offset: int = Field(default=0, ge=0, le=MAX_PG_INT32, description="Pagination offset.")

    @field_validator("ratings")
    @classmethod
    def validate_ratings(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        for rating in value:
            if rating < 1 or rating > 5:
                raise ValueError("Each rating value must be between 1 and 5.")
        return value

    @field_validator("days_of_week")
    @classmethod
    def validate_days_of_week(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        for day in value:
            if day < 1 or day > 7:
                raise ValueError("Each day_of_week must be between 1 (Mon) and 7 (Sun).")
        return value

    @model_validator(mode="after")
    def validate_ranges(self) -> "ReviewFilterParams":
        if (
            self.min_rating is not None
            and self.max_rating is not None
            and self.min_rating > self.max_rating
        ):
            raise ValueError("min_rating cannot exceed max_rating.")
        if (
            self.min_text_length is not None
            and self.max_text_length is not None
            and self.min_text_length > self.max_text_length
        ):
            raise ValueError("min_text_length cannot exceed max_text_length.")
        if (
            self.min_reply_time_hours is not None
            and self.max_reply_time_hours is not None
            and self.min_reply_time_hours > self.max_reply_time_hours
        ):
            raise ValueError("min_reply_time_hours cannot exceed max_reply_time_hours.")
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from > self.date_to
        ):
            raise ValueError("date_from cannot be after date_to.")
        if (
            self.updated_from is not None
            and self.updated_to is not None
            and self.updated_from > self.updated_to
        ):
            raise ValueError("updated_from cannot be after updated_to.")
        if (
            self.reply_date_from is not None
            and self.reply_date_to is not None
            and self.reply_date_from > self.reply_date_to
        ):
            raise ValueError("reply_date_from cannot be after reply_date_to.")
        if (
            self.min_sub_rating is not None
            and self.max_sub_rating is not None
            and self.min_sub_rating > self.max_sub_rating
        ):
            raise ValueError("min_sub_rating cannot exceed max_sub_rating.")
        if (self.min_sub_rating is not None or self.max_sub_rating is not None) and not (
            self.sub_rating_aspect and self.sub_rating_aspect.strip()
        ):
            raise ValueError(
                "sub_rating_aspect is required when filtering by min_sub_rating or max_sub_rating."
            )
        return self


class ReviewFilterCondition(BaseModel):
    """Single atomic predicate inside a boolean search group."""

    field: DSLField = Field(
        description="Whitelisted review field to filter on.",
        examples=["provider"],
    )
    op: DSLOperator = Field(
        description="Whitelisted comparison operator.",
        examples=["eq"],
    )
    value: Any = Field(
        default=None,
        description="Comparison value matching the field and operator.",
        examples=["2gis"],
    )

    @model_validator(mode="after")
    def validate_condition(self) -> "ReviewFilterCondition":
        if self.op == "is_null":
            if self.field not in _NULLABLE_DSL_FIELDS:
                raise ValueError(f"Operator 'is_null' is not supported for field '{self.field}'.")
            if self.value is not None and not isinstance(self.value, bool):
                raise ValueError("Operator 'is_null' expects a boolean value or null.")
            return self

        if self.op in {"contains", "not_contains"}:
            if self.field not in _STRING_DSL_FIELDS:
                raise ValueError(
                    f"Operator '{self.op}' is only supported for text/string fields."
                )
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError(f"Operator '{self.op}' requires a non-empty string value.")
            return self

        if self.op in {"gt", "gte", "lt", "lte"}:
            if self.field not in _ORDERED_DSL_FIELDS:
                raise ValueError(
                    f"Operator '{self.op}' is only supported for ordered fields "
                    "(rating, published_at, text_length, day_of_week, reply_time_hours)."
                )
            if self.value is None:
                raise ValueError(f"Operator '{self.op}' requires a non-null value.")

        if self.op == "in":
            if not isinstance(self.value, list) or len(self.value) == 0:
                raise ValueError("Operator 'in' requires a non-empty list value.")
            items = self.value
        else:
            if self.value is None:
                raise ValueError(f"Operator '{self.op}' requires a non-null value.")
            items = [self.value]

        for item in items:
            self._validate_typed_value(item)
        return self

    def _validate_typed_value(self, item: Any) -> None:
        if self.field == "provider":
            ProviderType(item)
        elif self.field == "rating":
            if isinstance(item, bool) or not isinstance(item, int) or not (1 <= item <= 5):
                raise ValueError("Field 'rating' requires integers between 1 and 5.")
        elif self.field == "text_length":
            if (
                isinstance(item, bool)
                or not isinstance(item, int)
                or not (0 <= item <= MAX_PG_INT32)
            ):
                raise ValueError(
                    f"Field 'text_length' requires integers between 0 and {MAX_PG_INT32}."
                )
        elif self.field == "day_of_week":
            if isinstance(item, bool) or not isinstance(item, int) or not (1 <= item <= 7):
                raise ValueError("Field 'day_of_week' requires integers between 1 and 7.")
        elif self.field == "reply_time_hours":
            if (
                isinstance(item, bool)
                or not isinstance(item, (int, float))
                or not math.isfinite(float(item))
                or float(item) < 0.0
            ):
                raise ValueError("Field 'reply_time_hours' requires a finite non-negative number.")
        elif self.field == "location_id":
            if isinstance(item, UUID):
                return
            if not isinstance(item, str):
                raise ValueError("Field 'location_id' requires a valid UUID.")
            UUID(item)
        elif self.field in _BOOLEAN_DSL_FIELDS:
            if not isinstance(item, bool):
                raise ValueError(f"Field '{self.field}' requires a boolean value.")
        elif self.field == "published_at":
            _parse_bound_datetime(item, is_upper=False)
        elif self.field in _STRING_DSL_FIELDS:
            if not isinstance(item, str) or "\x00" in item:
                raise ValueError(f"Field '{self.field}' requires a valid string without NUL bytes.")


def _validate_group_tree(group: "ReviewFilterGroup", depth: int = 1) -> int:
    if depth > MAX_DSL_DEPTH:
        raise ValueError(f"Filter group nesting depth cannot exceed {MAX_DSL_DEPTH}.")
    nodes = 1 + len(group.conditions)
    for child in group.groups:
        nodes += _validate_group_tree(child, depth + 1)
    if nodes > MAX_DSL_NODES:
        raise ValueError(f"Filter expression cannot exceed {MAX_DSL_NODES} nodes.")
    return nodes


class ReviewFilterGroup(BaseModel):
    """Recursive boolean filter tree supporting AND, OR, and NOT groups."""

    operator: Literal["and", "or", "not"] = Field(
        default="and",
        description="Boolean operator combining conditions and nested groups.",
    )
    conditions: list[ReviewFilterCondition] = Field(
        default_factory=list,
        description="Atomic filter conditions at this level.",
    )
    groups: list["ReviewFilterGroup"] = Field(
        default_factory=list,
        description="Nested boolean filter groups (max depth 4, max 30 nodes total).",
    )

    @model_validator(mode="after")
    def validate_tree_limits(self) -> "ReviewFilterGroup":
        _validate_group_tree(self, depth=1)
        return self


ReviewFilterGroup.model_rebuild()


REVIEW_SEARCH_OPENAPI_EXAMPLES: dict[str, dict[str, Any]] = {
    "twogis_rating_3": {
        "summary": "2ГИС с оценкой 3",
        "description": "Поиск отзывов из 2ГИС с точной оценкой 3 звезды.",
        "value": {
            "filter": {
                "operator": "and",
                "conditions": [
                    {"field": "provider", "op": "eq", "value": "2gis"},
                    {"field": "rating", "op": "eq", "value": 3},
                ],
                "groups": [],
            },
            "sort_by": "published_at",
            "sort_order": "desc",
            "limit": 20,
            "offset": 0,
        },
    },
    "yandex_full_year": {
        "summary": "Яндекс с 1 января по 31 декабря",
        "description": "Все отзывы Яндекс Карт за весь 2026 календарный год (UTC).",
        "value": {
            "filter": {
                "operator": "and",
                "conditions": [
                    {"field": "provider", "op": "eq", "value": "yandex"},
                    {"field": "published_at", "op": "gte", "value": "2026-01-01"},
                    {"field": "published_at", "op": "lte", "value": "2026-12-31"},
                ],
                "groups": [],
            },
            "sort_by": "published_at",
            "sort_order": "desc",
            "limit": 20,
            "offset": 0,
        },
    },
    "complex_or_negative_or_delivery_photos": {
        "summary": "Сложный OR: негатив без ответа в 2ГИС ИЛИ фото про доставку в Яндексе",
        "description": (
            "Комбинация OR из двух веток AND: "
            "(2ГИС AND рейтинг <= 2 AND без ответа) OR "
            "(Яндекс AND есть фото AND текст содержит 'доставк')."
        ),
        "value": {
            "filter": {
                "operator": "or",
                "conditions": [],
                "groups": [
                    {
                        "operator": "and",
                        "conditions": [
                            {"field": "provider", "op": "eq", "value": "2gis"},
                            {"field": "rating", "op": "lte", "value": 2},
                            {"field": "has_reply", "op": "eq", "value": False},
                        ],
                        "groups": [],
                    },
                    {
                        "operator": "and",
                        "conditions": [
                            {"field": "provider", "op": "eq", "value": "yandex"},
                            {"field": "has_photos", "op": "eq", "value": True},
                            {"field": "text", "op": "contains", "value": "доставк"},
                        ],
                        "groups": [],
                    },
                ],
            },
            "sort_by": "published_at",
            "sort_order": "desc",
            "limit": 20,
            "offset": 0,
        },
    },
}


class ReviewSearchRequest(BaseModel):
    """Request body for boolean DSL review search."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                item["value"] for item in REVIEW_SEARCH_OPENAPI_EXAMPLES.values()
            ]
        }
    )

    filter: ReviewFilterGroup = Field(
        default_factory=ReviewFilterGroup,
        description="Boolean DSL filter tree.",
    )
    sort_by: ReviewSortField = Field(default="published_at", description="Sort field.")
    sort_order: SortOrder = Field(default="desc", description="Sort direction.")
    limit: int = Field(default=50, ge=1, le=500, description="Page size (1..500).")
    offset: int = Field(default=0, ge=0, le=MAX_PG_INT32, description="Pagination offset.")

    @model_validator(mode="before")
    @classmethod
    def accept_direct_filter_group(cls, data: Any) -> Any:
        if isinstance(data, dict) and "filter" not in data and (
            "operator" in data or "conditions" in data or "groups" in data
        ):
            payload = dict(data)
            filter_dict = {
                key: payload.pop(key)
                for key in ("operator", "conditions", "groups")
                if key in payload
            }
            payload["filter"] = filter_dict
            return payload
        return data


class ReviewSliceAggregations(BaseModel):
    """Real-time slice aggregations computed over the same WHERE clause."""

    avg_rating: float | None = Field(
        default=None,
        description="Average star rating across matching reviews.",
        examples=[4.32],
    )
    rating_counts: dict[str, int] = Field(
        description="Counts per rating bucket '1'..'5'.",
        examples=[{"1": 2, "2": 3, "3": 10, "4": 25, "5": 60}],
    )
    with_reply_count: int = Field(default=0, description="Matching reviews with official reply.")
    with_photos_count: int = Field(default=0, description="Matching reviews with attached photos.")
    by_provider: dict[str, int] = Field(
        default_factory=dict,
        description="Matching review counts grouped by provider.",
        examples=[{"2gis": 40, "yandex": 60}],
    )


class ReviewListItem(BaseModel):
    """Normalized review item returned by search and listing endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    location_id: UUID
    location_name: str
    organization_id: UUID
    organization_name: str
    location_source_id: UUID
    provider: ProviderType
    source_subprovider: str | None = None
    external_review_id: str
    rating: int = Field(ge=1, le=5)
    text: str | None = None
    text_length: int = 0
    published_at: datetime | None = None
    edited_at: datetime | None = None
    author_name: str | None = None
    author_avatar_url: str | None = None
    author_meta: dict[str, Any] = Field(default_factory=dict)
    media: list[ReviewPhoto] = Field(default_factory=list)
    official_reply: OfficialReply | None = None
    is_deleted_at_source: bool = False
    deleted_at_source_at: datetime | None = None
    first_seen_at: datetime
    updated_at: datetime


class ReviewHistoryDetailItem(BaseModel):
    """Chronological mutation entry for a single review."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    change_type: str
    changed_fields: list[str] = Field(default_factory=list)
    old_rating: int | None = None
    new_rating: int | None = None
    old_text: str | None = None
    new_text: str | None = None
    old_official_reply: dict[str, Any] | None = None
    new_official_reply: dict[str, Any] | None = None
    recorded_at: datetime


class ReviewDetailResponse(ReviewListItem):
    """Detailed review view with extracted metadata and full edit/deletion history."""

    extracted_details: dict[str, Any] = Field(default_factory=dict)
    history: list[ReviewHistoryDetailItem] = Field(default_factory=list)


class ReviewSearchResponse(BaseModel):
    """Paginated review search response with slice aggregations."""

    total: int = Field(description="Total matching reviews before pagination.")
    limit: int
    offset: int
    items: list[ReviewListItem]
    aggregations: ReviewSliceAggregations


class OrganizationListItem(BaseModel):
    """Organization list item with branch count."""

    id: UUID
    name: str
    branches_count: int = 0
    created_at: datetime
    updated_at: datetime


class OrganizationListResponse(BaseModel):
    """List of organizations."""

    total: int
    items: list[OrganizationListItem]


class DiscoverBranchesRequest(BaseModel):
    """Request payload for discovering sibling 2GIS branches."""

    target: str = Field(
        description="Existing location UUID or 2GIS branch URL.",
        examples=["https://2gis.ru/novosibirsk/firm/70000001097251498"],
    )
    add_to_db: bool = Field(
        default=False,
        description="Persist newly discovered branches into PostgreSQL.",
    )
    limit: int = Field(default=20, ge=1, le=50, description="Max branches to inspect.")


class DiscoverBranchesResponse(BaseModel):
    """Result of 2GIS branch discovery."""

    organization_name: str | None = None
    discovered_count: int
    added_count: int
    candidates: list[BranchCandidate] = Field(default_factory=list)
    created_location_ids: list[UUID] = Field(default_factory=list)


class LocationSourceSummary(BaseModel):
    """Public summary of a provider listing attached to a location."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider: ProviderType
    raw_url: str
    canonical_url: str | None = None
    external_place_id: str | None = None
    parsed_address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rating: Decimal | None = None
    ratings_count: int | None = None
    reviews_count: int | None = None
    last_sync_status: SyncStatus | None = None
    last_synced_at: datetime | None = None
    last_error: str | None = None
    backfill_completed: bool = False
    backfill_offset: int = 0


class LocationResponse(BaseModel):
    """Location details including attached sources and geo warnings."""

    id: UUID
    organization_id: UUID
    organization_name: str
    name: str
    address: str | None = None
    weighted_rating: Decimal | None = None
    total_ratings_count: int = 0
    total_reviews_count: int = 0
    validation_warnings: list[GeoWarning] = Field(default_factory=list)
    is_synced: bool = False
    sources: list[LocationSourceSummary] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class LocationListResponse(BaseModel):
    """List of registered locations."""

    total: int
    items: list[LocationResponse]


class LocationCreateRequest(BaseModel):
    """Create a branch and resolve one or more map URLs."""

    org_name: str = Field(
        min_length=1,
        max_length=255,
        description="Organization name (created if absent).",
        examples=["Восток Суши"],
    )
    name: str = Field(
        min_length=1,
        max_length=255,
        description="Branch/location display name.",
        examples=["Восток Суши — Красный проспект"],
    )
    urls: list[str] = Field(
        min_length=1,
        description="One or more map listing URLs (2GIS, Google Maps, Yandex Maps).",
        examples=[["https://2gis.ru/novosibirsk/firm/70000001097251498"]],
    )
    address: str | None = Field(
        default=None,
        description="Optional street address.",
        examples=["Красный проспект, 100"],
    )

    @field_validator("org_name", "name")
    @classmethod
    def validate_trimmed_varchar(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be empty or whitespace only.")
        if len(cleaned) > 255:
            raise ValueError("Value length cannot exceed 255 characters.")
        return cleaned


class LocationSourceCreateRequest(BaseModel):
    """Attach or update a map provider URL on an existing location."""

    url: str = Field(
        min_length=1,
        description="Map provider URL (2GIS, Google Maps, or Yandex Maps).",
        examples=["https://yandex.ru/maps/org/1234567890/"],
    )


class LocationSourceAttachResponse(BaseModel):
    """Response after attaching a source and recalculating geo warnings."""

    location_id: UUID
    source: LocationSourceSummary
    validation_warnings: list[GeoWarning] = Field(default_factory=list)


class SyncLocationRequest(BaseModel):
    """Synchronization parameters for a single location."""

    providers: list[ProviderType] | None = Field(
        default=None,
        description="Optional subset of providers to sync.",
        examples=[[ProviderType.TWOGIS]],
    )
    mode: SyncMode = Field(default=SyncMode.DELTA, description="Sync mode: delta or full.")
    max_reviews: int | None = Field(
        default=None,
        ge=1,
        le=MAX_PG_INT32,
        description="Maximum reviews to fetch per provider.",
    )
    time_budget_sec: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description="Soft per-source time budget in seconds.",
    )
    background: bool = Field(
        default=False,
        description="Run synchronization in FastAPI BackgroundTasks and return 202 Accepted.",
    )


class SyncOrganizationRequest(BaseModel):
    """Synchronization parameters for all branches of an organization."""

    only_unsynced: bool = Field(
        default=False,
        description="Sync only branches that have never been synced on at least one source.",
    )
    providers: list[ProviderType] | None = Field(
        default=None,
        description="Optional subset of providers to sync.",
    )
    mode: SyncMode = Field(default=SyncMode.DELTA, description="Sync mode: delta or full.")
    max_reviews: int | None = Field(default=None, ge=1, le=MAX_PG_INT32)
    time_budget_sec: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    background: bool = Field(
        default=False,
        description="Run synchronization in BackgroundTasks and return 202 Accepted.",
    )


SyncTaskState = Literal["pending", "running", "completed", "failed"]


class SyncTaskAcceptedResponse(BaseModel):
    """202 Accepted payload returned when background=true."""

    task_id: UUID
    status: SyncTaskState
    task_type: Literal["location", "organization"]
    target: str
    status_url: str


class OrganizationBranchSyncResult(BaseModel):
    """Sync report for a single branch inside organization batch sync."""

    location_id: UUID
    location_name: str
    report: LocationSyncReport


class OrganizationSyncResponse(BaseModel):
    """Aggregated response for synchronous or completed organization sync."""

    organization: str
    branches_synced: int
    results: list[OrganizationBranchSyncResult] = Field(default_factory=list)


class SyncTaskStatusResponse(BaseModel):
    """Status and result of a background synchronization task."""

    task_id: UUID
    task_type: Literal["location", "organization"]
    target: str
    status: SyncTaskState
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: LocationSyncReport | OrganizationSyncResponse | None = None
    error: str | None = None


class SyncRunItem(BaseModel):
    """Audit record of a single provider synchronization run."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    location_source_id: UUID
    location_id: UUID
    location_name: str
    provider: ProviderType
    mode: SyncMode
    status: SyncStatus
    fetched_count: int
    inserted_count: int
    updated_count: int
    deleted_count: int
    pages_processed: int
    stop_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int
    started_at: datetime
    finished_at: datetime | None = None


class SyncRunListResponse(BaseModel):
    """Paginated list of synchronization runs."""

    total: int
    limit: int
    offset: int
    items: list[SyncRunItem]


TrendGranularity = Literal["day", "week", "month"]
BenchmarkGroupBy = Literal["provider", "location"]
RatingChangeDirection = Literal["all", "upgrade", "downgrade", "deleted"]
RatingChangeType = Literal["upgrade", "downgrade", "text_edit", "deleted"]
AttentionSortBy = Literal["priority", "newest", "oldest"]
PivotDimension = Literal[
    "provider",
    "location",
    "organization",
    "rating",
    "month",
    "week",
    "day_of_week",
    "has_reply",
    "has_photos",
    "source_subprovider",
]
PivotSortField = Literal[
    "reviews_count",
    "avg_rating",
    "negative_share_pct",
    "reply_rate_pct",
    "dimension",
]


class AnalyticsFilterParams(BaseModel):
    """Shared filter scope for analytical aggregations."""

    org_id: UUID | None = Field(default=None, description="Filter by organization UUID.")
    org_name: str | None = Field(
        default=None,
        description="Case-insensitive substring match on organization name.",
        examples=["Суши Восток"],
    )
    location_ids: list[UUID] | None = Field(
        default=None,
        description="Filter by one or more location UUIDs.",
    )
    providers: list[ProviderType] | None = Field(
        default=None,
        description="Filter by map providers (2gis, google, yandex).",
    )
    date_from: FromDateTime = Field(
        default=None,
        description="Lower UTC boundary (date-only treated as 00:00:00Z).",
        examples=["2026-01-01"],
    )
    date_to: ToDateTime = Field(
        default=None,
        description="Upper UTC boundary (date-only treated as 23:59:59.999999Z).",
        examples=["2026-12-31"],
    )

    @model_validator(mode="after")
    def validate_date_range(self) -> "AnalyticsFilterParams":
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from > self.date_to
        ):
            raise ValueError("date_from cannot be after date_to.")
        return self

    def to_review_filter_params(
        self,
        *,
        is_deleted: DeletedFilterMode = "active",
    ) -> ReviewFilterParams:
        """Convert analytical scope into ReviewFilterParams for shared SQL compilation."""
        return ReviewFilterParams(
            org_id=self.org_id,
            org_name=self.org_name,
            location_ids=self.location_ids,
            providers=self.providers,
            date_from=self.date_from,
            date_to=self.date_to,
            is_deleted=is_deleted,
        )


class TrendBucket(BaseModel):
    """Single time-series bucket for review trends."""

    period_start: str = Field(
        description="ISO date representing the start of the UTC time bucket.",
        examples=["2026-11-01"],
    )
    provider: str | None = Field(
        default=None,
        description="Provider name when split_by_provider=true.",
    )
    reviews_count: int = Field(description="Total active reviews in this bucket.")
    avg_rating: float | None = Field(default=None, description="Average star rating.")
    negative_count: int = Field(description="Count of 1–3★ reviews.")
    negative_share_pct: float = Field(description="Share of 1–3★ reviews (%).")
    positive_count: int = Field(description="Count of 4–5★ reviews.")
    reply_rate_pct: float = Field(description="Share of reviews with an official reply (%).")
    with_photos_count: int = Field(description="Count of reviews with photos.")


class SnapshotSeriesPoint(BaseModel):
    """Historical platform snapshot point for a single location."""

    captured_at: datetime
    provider: ProviderType
    rating: Decimal | None = None
    ratings_count: int | None = None
    reviews_count: int | None = None
    average_check_rub: int | None = None


class TrendsResponse(BaseModel):
    """Time-series review trends and optional location snapshot history."""

    granularity: TrendGranularity
    split_by_provider: bool
    buckets: list[TrendBucket] = Field(default_factory=list)
    snapshot_series: list[SnapshotSeriesPoint] = Field(default_factory=list)


class BenchmarkRow(BaseModel):
    """Performance and SLA metrics for one provider or branch."""

    key: str = Field(description="Provider slug or location UUID.")
    label: str = Field(description="Human-readable provider or branch name.")
    reviews_count: int = Field(description="Active reviews count in the filtered slice.")
    avg_rating: float | None = Field(default=None, description="Average review rating.")
    negative_share_pct: float = Field(description="Share of 1–3★ reviews (%).")
    positive_share_pct: float = Field(description="Share of 4–5★ reviews (%).")
    response_rate_pct: float = Field(description="Official reply coverage across all reviews (%).")
    negative_response_rate_pct: float | None = Field(
        default=None,
        description="Official reply coverage across 1–3★ negative reviews (%).",
    )
    median_reply_time_hours: float | None = Field(
        default=None,
        description="Median reply delay in hours (percentile_cont(0.5) for valid intervals).",
    )
    with_photos_share_pct: float = Field(description="Share of reviews with attached photos (%).")
    official_rating: Decimal | None = Field(
        default=None,
        description="Weighted official platform card rating from location_sources.",
    )
    official_ratings_count: int | None = Field(
        default=None,
        description="Total official ratings count from location_sources.",
    )
    avg_check_rub: int | None = Field(
        default=None,
        description="Average check in RUB extracted from source metadata.",
    )
    sub_ratings_avg: dict[str, float] = Field(
        default_factory=dict,
        description="Averaged platform sub-ratings (e.g. food, service, atmosphere).",
    )


class BenchmarkResponse(BaseModel):
    """Cross-provider or cross-branch benchmark comparison."""

    group_by: BenchmarkGroupBy
    rows: list[BenchmarkRow] = Field(default_factory=list)


class RatingChangesSummary(BaseModel):
    """Summary counters for rating mutations and deletions."""

    upgrades_count: int = Field(default=0, description="Reviews where rating increased.")
    downgrades_count: int = Field(default=0, description="Reviews where rating decreased.")
    text_only_edits_count: int = Field(
        default=0,
        description="Reviews where text changed without a rating change.",
    )
    deleted_count: int = Field(default=0, description="Reviews marked deleted at source.")
    avg_rating_delta: float | None = Field(
        default=None,
        description="Average rating delta across all rating-changing events.",
    )


class RatingChangeItem(BaseModel):
    """Single review edit or deletion audit item."""

    review_id: UUID
    provider: ProviderType
    location_id: UUID
    location_name: str
    author_name: str | None = None
    change_type: RatingChangeType
    old_rating: int | None = None
    new_rating: int | None = None
    rating_delta: int | None = None
    changed_at: datetime
    has_official_reply: bool
    text_snippet: str | None = None


class RatingChangesResponse(BaseModel):
    """Reputation audit across review edits and deletions."""

    direction: RatingChangeDirection
    total: int
    limit: int
    offset: int
    summary: RatingChangesSummary
    items: list[RatingChangeItem] = Field(default_factory=list)


class AttentionQueueSummary(BaseModel):
    """Overview metrics for unanswered negative review queue."""

    total_attention: int = 0
    critical_1_star_count: int = 0
    avg_wait_hours: float | None = None
    by_provider: dict[str, int] = Field(default_factory=dict)
    by_location: dict[str, int] = Field(default_factory=dict)


class AttentionQueueItem(BaseModel):
    """Prioritized problematic review requiring business response."""

    review_id: UUID
    provider: ProviderType
    location_id: UUID
    location_name: str
    organization_name: str
    rating: int = Field(ge=1, le=5)
    published_at: datetime | None = None
    author_name: str | None = None
    text: str | None = None
    has_photos: bool = False
    overdue_hours: float = Field(description="Hours elapsed since review publication.")
    overdue_days: float = Field(description="Days elapsed since review publication.")


class AttentionQueueResponse(BaseModel):
    """Paginated prioritized queue of problematic reviews."""

    max_rating: int
    unanswered_only: bool
    sort_by: AttentionSortBy
    limit: int
    offset: int
    summary: AttentionQueueSummary
    items: list[AttentionQueueItem] = Field(default_factory=list)


class KeywordSentimentItem(BaseModel):
    """Sentiment breakdown for a single keyword/root."""

    keyword: str
    mentions_count: int = 0
    share_of_reviews_pct: float = 0.0
    avg_rating: float | None = None
    positive_count: int = Field(default=0, description="4–5★ mentions.")
    neutral_count: int = Field(default=0, description="3★ mentions.")
    negative_count: int = Field(default=0, description="1–2★ mentions.")
    negative_share_pct: float = 0.0
    sample_negative_snippets: list[str] = Field(
        default_factory=list,
        description="Up to 2 short snippets from 1–2★ reviews mentioning this keyword.",
    )


class KeywordSentimentResponse(BaseModel):
    """Keyword sentiment analysis across the filtered review slice."""

    total_reviews_in_slice: int
    search_in_replies: bool
    items: list[KeywordSentimentItem] = Field(default_factory=list)


ANALYTICS_PIVOT_OPENAPI_EXAMPLES: dict[str, dict[str, Any]] = {
    "providers_by_day_of_week_2026": {
        "summary": "Сравнение площадок по дням недели за 2026 год",
        "description": "Группировка по площадке и дню недели за весь 2026 год.",
        "value": {
            "filter": {
                "operator": "and",
                "conditions": [
                    {"field": "published_at", "op": "gte", "value": "2026-01-01"},
                    {"field": "published_at", "op": "lte", "value": "2026-12-31"},
                ],
                "groups": [],
            },
            "include_deleted": False,
            "group_by": ["provider", "day_of_week"],
            "sort_by": "dimension",
            "sort_order": "asc",
            "limit": 100,
        },
    },
    "photos_impact_by_provider": {
        "summary": "Влияние наличия фото на средний рейтинг по площадкам",
        "description": "Сравнение среднего рейтинга и доли негатива с фото и без фото.",
        "value": {
            "filter": None,
            "include_deleted": False,
            "group_by": ["provider", "has_photos"],
            "sort_by": "reviews_count",
            "sort_order": "desc",
            "limit": 100,
        },
    },
    "negative_reply_sla_by_location": {
        "summary": "SLA ответов по филиалам только среди негативных 1–3★ отзывов",
        "description": "Распределение ответов на негатив 1–3★ по филиалам и времени ответа.",
        "value": {
            "filter": {
                "operator": "and",
                "conditions": [{"field": "rating", "op": "lte", "value": 3}],
                "groups": [],
            },
            "include_deleted": False,
            "group_by": ["location", "has_reply"],
            "sort_by": "reviews_count",
            "sort_order": "desc",
            "limit": 100,
        },
    },
}


class AnalyticsPivotRequest(BaseModel):
    """Universal pivot table constructor request."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                item["value"] for item in ANALYTICS_PIVOT_OPENAPI_EXAMPLES.values()
            ]
        }
    )

    filter: ReviewFilterGroup | None = Field(
        default=None,
        description="Optional boolean DSL filter tree (AND/OR/NOT).",
    )
    include_deleted: bool = Field(
        default=False,
        description=(
            "Include soft-deleted reviews when filter does not explicitly query is_deleted."
        ),
    )
    group_by: list[PivotDimension] = Field(
        min_length=1,
        max_length=2,
        description="1 or 2 unique dimensions to group by.",
        examples=[["provider", "has_photos"]],
    )
    sort_by: PivotSortField = Field(
        default="reviews_count",
        description="Metric or dimension to sort buckets by.",
    )
    sort_order: SortOrder = Field(default="desc", description="Sort order.")
    limit: int = Field(default=100, ge=1, le=500, description="Maximum number of buckets.")

    @field_validator("group_by")
    @classmethod
    def validate_unique_dimensions(cls, value: list[PivotDimension]) -> list[PivotDimension]:
        if len(set(value)) != len(value):
            raise ValueError("group_by dimensions must be unique.")
        return value


class PivotBucket(BaseModel):
    """Single aggregated cell/row in a pivot table."""

    dimensions: dict[str, Any] = Field(
        description="Mapping of requested dimension names to bucket values."
    )
    reviews_count: int
    share_pct: float = Field(description="Share of total_matching_reviews (%).")
    avg_rating: float | None = None
    negative_share_pct: float = Field(description="Share of 1–3★ reviews (%).")
    reply_rate_pct: float = Field(description="Share of reviews with an official reply (%).")
    median_reply_time_hours: float | None = Field(
        default=None,
        description="Median official reply delay in hours.",
    )


class AnalyticsPivotResponse(BaseModel):
    """Pivot table aggregation result with overall slice totals."""

    group_by: list[PivotDimension]
    total_matching_reviews: int
    overall_avg_rating: float | None = None
    overall_reply_rate_pct: float = 0.0
    overall_negative_share_pct: float = 0.0
    buckets: list[PivotBucket] = Field(default_factory=list)
