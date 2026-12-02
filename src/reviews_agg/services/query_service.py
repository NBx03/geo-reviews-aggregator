"""Query, boolean DSL search, slice aggregation, and export service for reviews and entities."""

import csv
import io
import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

import openpyxl
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    and_,
    case,
    cast,
    delete,
    exists,
    func,
    not_,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from reviews_agg.config import settings
from reviews_agg.db.models import (
    Location,
    LocationSource,
    Organization,
    ProviderType,
    Review,
    ReviewHistory,
    SyncRun,
    SyncStatus,
)
from reviews_agg.providers.google import has_saved_auth_session
from reviews_agg.providers.yandex import has_yandex_profile_cookies
from reviews_agg.repositories import get_location_with_sources, get_organization_with_locations
from reviews_agg.schemas.api import (
    DoctorCheckItem,
    DoctorResponse,
    ExportFormat,
    HealthResponse,
    LocationResponse,
    LocationSourceSummary,
    OrganizationListItem,
    ReviewDetailResponse,
    ReviewFilterCondition,
    ReviewFilterGroup,
    ReviewFilterParams,
    ReviewHistoryDetailItem,
    ReviewListItem,
    ReviewSearchRequest,
    ReviewSearchResponse,
    ReviewSliceAggregations,
    ReviewSortField,
    SortOrder,
    SyncRunItem,
    _parse_bound_datetime,
)
from reviews_agg.schemas.domain import GeoWarning, OfficialReply, ReviewPhoto

MAX_EXPORT_ROWS = 10_000
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

EFFECTIVE_DATE_EXPR = func.coalesce(Review.published_at, Review.updated_at, Review.fetched_at)
REPLY_TEXT_EXPR = func.coalesce(Review.official_reply["text"].astext, "")
REPLY_AT_EXPR = func.nullif(Review.official_reply["replied_at"].astext, "").cast(
    DateTime(timezone=True)
)
SUBPROVIDER_EXPR = Review.author_meta["source_platform"].astext
TEXT_LENGTH_EXPR = func.char_length(func.coalesce(Review.text, ""))
HAS_TEXT_EXPR = and_(Review.text.is_not(None), func.btrim(Review.text) != "")
HAS_PHOTOS_EXPR = func.jsonb_array_length(Review.photos) > 0
HAS_REPLY_EXPR = and_(
    Review.official_reply.is_not(None),
    func.btrim(REPLY_TEXT_EXPR) != "",
)

_EFFECTIVE_DATE_EXPR = EFFECTIVE_DATE_EXPR
_REPLY_TEXT_EXPR = REPLY_TEXT_EXPR
_REPLY_AT_EXPR = REPLY_AT_EXPR
_SUBPROVIDER_EXPR = SUBPROVIDER_EXPR
_TEXT_LENGTH_EXPR = TEXT_LENGTH_EXPR
_HAS_TEXT_EXPR = HAS_TEXT_EXPR
_HAS_PHOTOS_EXPR = HAS_PHOTOS_EXPR
_HAS_REPLY_EXPR = HAS_REPLY_EXPR
_DAY_OF_WEEK_EXPR = func.extract("isodow", func.timezone("UTC", EFFECTIVE_DATE_EXPR)).cast(
    Integer
)
_VALID_REPLY_TIME_CLAUSE = and_(
    HAS_REPLY_EXPR,
    Review.published_at.is_not(None),
    REPLY_AT_EXPR.is_not(None),
    REPLY_AT_EXPR >= Review.published_at,
)
_REPLY_TIME_HOURS_EXPR = func.extract("epoch", REPLY_AT_EXPR - Review.published_at) / 3600.0
_EXPORT_HEADERS = [
    "id",
    "organization_name",
    "location_name",
    "provider",
    "source_subprovider",
    "external_review_id",
    "rating",
    "author_name",
    "text",
    "published_at",
    "edited_at",
    "photos_count",
    "has_reply",
    "official_reply_text",
    "official_reply_at",
    "is_deleted_at_source",
    "first_seen_at",
    "updated_at",
]
_WAS_EDITED_EXPR = exists(
    select(ReviewHistory.id).where(
        ReviewHistory.review_id == Review.id,
        or_(
            ReviewHistory.changed_fields.contains(["rating"]),
            ReviewHistory.changed_fields.contains(["text"]),
        ),
    )
)


def sanitize_spreadsheet_cell(value: str | None) -> str:
    """Prevent CSV/XLSX formula injection on cells starting with =, +, -, or @."""
    if not value:
        return ""
    cleaned = _XML_ILLEGAL_CHARS_RE.sub("", value)
    stripped = cleaned.lstrip(" \t\r\n")
    if stripped and stripped[0] in ("=", "+", "-", "@"):
        return f"'{cleaned}"
    return cleaned


def ilike_contains(column: ColumnElement[Any], needle: str) -> ColumnElement[bool]:
    """Build an escaped case-insensitive substring predicate."""
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


_ilike_contains = ilike_contains


def _is_pure_date_input(value: Any) -> bool:
    if isinstance(value, datetime):
        return False
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return True
    if isinstance(value, str):
        raw = value.strip()
        return len(raw) == 10 and "T" not in raw and " " not in raw
    return False


def tree_references_field(group: ReviewFilterGroup, field_name: str) -> bool:
    """Return True if any condition in the DSL tree targets `field_name`."""
    if any(cond.field == field_name for cond in group.conditions):
        return True
    return any(tree_references_field(child, field_name) for child in group.groups)


_tree_references_field = tree_references_field


def _parse_photos(raw_photos: Any) -> list[ReviewPhoto]:
    photos: list[ReviewPhoto] = []
    if not isinstance(raw_photos, list):
        return photos
    for item in raw_photos:
        if isinstance(item, dict) and item.get("url"):
            try:
                photos.append(ReviewPhoto.model_validate(item))
            except Exception:
                continue
    return photos


def _parse_reply(raw_reply: Any) -> OfficialReply | None:
    if not isinstance(raw_reply, dict) or not raw_reply.get("text"):
        return None
    try:
        return OfficialReply.model_validate(raw_reply)
    except Exception:
        return None


def _map_review_item(
    review: Review,
    source: LocationSource,
    location: Location,
    organization: Organization,
) -> ReviewListItem:
    author_meta = dict(review.author_meta or {})
    subprovider = author_meta.get("source_platform")
    return ReviewListItem(
        id=review.id,
        location_id=location.id,
        location_name=location.name,
        organization_id=organization.id,
        organization_name=organization.name,
        location_source_id=source.id,
        provider=source.provider,
        source_subprovider=str(subprovider) if subprovider is not None else None,
        external_review_id=review.external_review_id,
        rating=review.rating,
        text=review.text,
        text_length=len(review.text or ""),
        published_at=review.published_at,
        edited_at=review.edited_at,
        author_name=review.author_name,
        author_avatar_url=review.author_avatar_url,
        author_meta=author_meta,
        media=_parse_photos(review.photos),
        official_reply=_parse_reply(review.official_reply),
        is_deleted_at_source=review.is_deleted_at_source,
        deleted_at_source_at=review.deleted_at_source_at,
        first_seen_at=review.fetched_at,
        updated_at=review.updated_at,
    )


def _map_source_summary(src: LocationSource) -> LocationSourceSummary:
    return LocationSourceSummary(
        id=src.id,
        provider=src.provider,
        raw_url=src.raw_url,
        canonical_url=src.canonical_url,
        external_place_id=src.external_place_id,
        parsed_address=src.parsed_address,
        latitude=src.latitude,
        longitude=src.longitude,
        rating=src.rating,
        ratings_count=src.ratings_count,
        reviews_count=src.reviews_count,
        last_sync_status=src.last_sync_status,
        last_synced_at=src.last_synced_at,
        last_error=src.last_error,
        backfill_completed=src.backfill_completed,
        backfill_offset=src.backfill_offset,
    )


def _map_location_response(loc: Location) -> LocationResponse:
    sources = sorted(loc.sources, key=lambda s: s.provider.value)
    is_synced = bool(sources) and not all(s.last_synced_at is None for s in sources)
    warnings = [GeoWarning.model_validate(item) for item in (loc.validation_warnings or [])]
    return LocationResponse(
        id=loc.id,
        organization_id=loc.organization_id,
        organization_name=loc.organization.name,
        name=loc.name,
        address=loc.address,
        weighted_rating=loc.weighted_rating,
        total_ratings_count=loc.total_ratings_count,
        total_reviews_count=loc.total_reviews_count,
        validation_warnings=warnings,
        is_synced=is_synced,
        sources=[_map_source_summary(s) for s in sources],
        created_at=loc.created_at,
        updated_at=loc.updated_at,
    )


class ReviewQueryService:
    """Service layer for flexible SQL review filtering, DSL search, aggregations, and exports."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    def _build_filter_clauses(self, filters: ReviewFilterParams) -> list[ColumnElement[bool]]:
        clauses: list[ColumnElement[bool]] = []

        if filters.org_id is not None:
            clauses.append(Organization.id == filters.org_id)
        if filters.org_name and filters.org_name.strip():
            clauses.append(_ilike_contains(Organization.name, filters.org_name.strip()))
        if filters.location_ids is not None:
            clauses.append(Location.id.in_(filters.location_ids))
        if filters.providers is not None:
            clauses.append(LocationSource.provider.in_(filters.providers))
        if filters.source_subprovider and filters.source_subprovider.strip():
            clauses.append(
                func.lower(_SUBPROVIDER_EXPR) == filters.source_subprovider.strip().lower()
            )

        if filters.ratings is not None:
            clauses.append(Review.rating.in_(filters.ratings))
        if filters.min_rating is not None:
            clauses.append(Review.rating >= filters.min_rating)
        if filters.max_rating is not None:
            clauses.append(Review.rating <= filters.max_rating)

        if filters.date_from is not None:
            clauses.append(_EFFECTIVE_DATE_EXPR >= filters.date_from)
        if filters.date_to is not None:
            clauses.append(_EFFECTIVE_DATE_EXPR <= filters.date_to)
        if filters.updated_from is not None:
            clauses.append(Review.updated_at >= filters.updated_from)
        if filters.updated_to is not None:
            clauses.append(Review.updated_at <= filters.updated_to)
        if filters.reply_date_from is not None:
            clauses.append(
                and_(
                    Review.official_reply.is_not(None),
                    _REPLY_AT_EXPR.is_not(None),
                    _REPLY_AT_EXPR >= filters.reply_date_from,
                )
            )
        if filters.reply_date_to is not None:
            clauses.append(
                and_(
                    Review.official_reply.is_not(None),
                    _REPLY_AT_EXPR.is_not(None),
                    _REPLY_AT_EXPR <= filters.reply_date_to,
                )
            )

        if filters.q and filters.q.strip():
            needle = filters.q.strip()
            text_match = and_(Review.text.is_not(None), _ilike_contains(Review.text, needle))
            if filters.search_in_replies:
                reply_match = and_(
                    Review.official_reply.is_not(None),
                    Review.official_reply["text"].astext.is_not(None),
                    _ilike_contains(Review.official_reply["text"].astext, needle),
                )
                clauses.append(or_(text_match, reply_match))
            else:
                clauses.append(text_match)

        if filters.exclude_q and filters.exclude_q.strip():
            excl = filters.exclude_q.strip()
            text_excl = or_(Review.text.is_(None), ~_ilike_contains(Review.text, excl))
            if filters.search_in_replies:
                reply_excl = or_(
                    Review.official_reply.is_(None),
                    Review.official_reply["text"].astext.is_(None),
                    ~_ilike_contains(Review.official_reply["text"].astext, excl),
                )
                clauses.append(and_(text_excl, reply_excl))
            else:
                clauses.append(text_excl)

        if filters.author and filters.author.strip():
            clauses.append(
                and_(
                    Review.author_name.is_not(None),
                    _ilike_contains(Review.author_name, filters.author.strip()),
                )
            )

        if filters.has_text is True:
            clauses.append(_HAS_TEXT_EXPR)
        elif filters.has_text is False:
            clauses.append(~_HAS_TEXT_EXPR)

        if filters.has_photos is True:
            clauses.append(_HAS_PHOTOS_EXPR)
        elif filters.has_photos is False:
            clauses.append(~_HAS_PHOTOS_EXPR)

        if filters.has_reply is True:
            clauses.append(_HAS_REPLY_EXPR)
        elif filters.has_reply is False:
            clauses.append(~_HAS_REPLY_EXPR)

        if filters.is_deleted == "active":
            clauses.append(Review.is_deleted_at_source.is_(False))
        elif filters.is_deleted == "deleted":
            clauses.append(Review.is_deleted_at_source.is_(True))

        if filters.was_edited is True:
            clauses.append(_WAS_EDITED_EXPR)
        elif filters.was_edited is False:
            clauses.append(~_WAS_EDITED_EXPR)

        if filters.min_text_length is not None:
            clauses.append(_TEXT_LENGTH_EXPR >= filters.min_text_length)
        if filters.max_text_length is not None:
            clauses.append(_TEXT_LENGTH_EXPR <= filters.max_text_length)

        if filters.min_reply_time_hours is not None or filters.max_reply_time_hours is not None:
            clauses.append(_VALID_REPLY_TIME_CLAUSE)
            if filters.min_reply_time_hours is not None:
                clauses.append(_REPLY_TIME_HOURS_EXPR >= filters.min_reply_time_hours)
            if filters.max_reply_time_hours is not None:
                clauses.append(_REPLY_TIME_HOURS_EXPR <= filters.max_reply_time_hours)

        if filters.days_of_week is not None:
            clauses.append(_DAY_OF_WEEK_EXPR.in_(filters.days_of_week))

        if filters.sub_rating_aspect and filters.sub_rating_aspect.strip():
            aspect = filters.sub_rating_aspect.strip()
            sub_val_text = Review.raw_payload["extracted_details"]["sub_ratings"][aspect].astext
            clauses.append(sub_val_text.is_not(None))
            if filters.min_sub_rating is not None or filters.max_sub_rating is not None:
                numeric_re = r"^[0-9]{1,6}(\.[0-9]{1,6})?$"
                sub_val_num = case(
                    (sub_val_text.op("~")(numeric_re), cast(sub_val_text, Float)),
                    else_=None,
                )
                clauses.append(sub_val_num.is_not(None))
                if filters.min_sub_rating is not None:
                    clauses.append(sub_val_num >= float(filters.min_sub_rating))
                if filters.max_sub_rating is not None:
                    clauses.append(sub_val_num <= float(filters.max_sub_rating))

        return clauses

    def _compile_condition(self, cond: ReviewFilterCondition) -> ColumnElement[bool]:
        field = cond.field
        op = cond.op
        val = cond.value

        if field in {"has_reply", "has_photos", "has_text"}:
            bool_expr = {
                "has_reply": _HAS_REPLY_EXPR,
                "has_photos": _HAS_PHOTOS_EXPR,
                "has_text": _HAS_TEXT_EXPR,
            }[field]
            return self._compile_boolean_expr(bool_expr, op, val)

        if field == "is_deleted":
            return self._compile_boolean_expr(Review.is_deleted_at_source, op, val)

        if field == "published_at":
            return self._compile_datetime_condition(_EFFECTIVE_DATE_EXPR, op, val)

        if field == "source_subprovider":
            col: ColumnElement[Any] = func.lower(_SUBPROVIDER_EXPR)
            if op == "is_null":
                return (
                    _SUBPROVIDER_EXPR.is_(None)
                    if val in (True, None)
                    else _SUBPROVIDER_EXPR.is_not(None)
                )
            if op == "contains":
                return and_(
                    _SUBPROVIDER_EXPR.is_not(None),
                    _ilike_contains(_SUBPROVIDER_EXPR, str(val)),
                )
            if op == "not_contains":
                return or_(
                    _SUBPROVIDER_EXPR.is_(None),
                    ~_ilike_contains(_SUBPROVIDER_EXPR, str(val)),
                )
            if op == "in":
                return and_(
                    _SUBPROVIDER_EXPR.is_not(None),
                    col.in_([str(item).strip().lower() for item in val]),
                )
            if op == "eq":
                return and_(
                    _SUBPROVIDER_EXPR.is_not(None),
                    col == str(val).strip().lower(),
                )
            if op == "ne":
                return or_(_SUBPROVIDER_EXPR.is_(None), col != str(val).strip().lower())

        if field == "reply_time_hours":
            return self._compile_reply_time_condition(op, val)

        column_map: dict[str, tuple[ColumnElement[Any], bool]] = {
            "provider": (LocationSource.provider, False),
            "rating": (Review.rating, False),
            "org_name": (Organization.name, False),
            "location_id": (Location.id, False),
            "text": (Review.text, True),
            "author_name": (Review.author_name, True),
            "text_length": (_TEXT_LENGTH_EXPR, False),
            "day_of_week": (_DAY_OF_WEEK_EXPR, False),
        }
        col, is_nullable = column_map[field]

        if op == "is_null":
            return col.is_(None) if val in (True, None) else col.is_not(None)

        if op == "contains":
            return and_(col.is_not(None), _ilike_contains(col, str(val)))
        if op == "not_contains":
            return or_(col.is_(None), ~_ilike_contains(col, str(val)))

        converted = self._coerce_condition_value(field, op, val)
        if op == "eq":
            return and_(col.is_not(None), col == converted) if is_nullable else (col == converted)
        if op == "ne":
            return or_(col.is_(None), col != converted) if is_nullable else (col != converted)
        if op == "in":
            return (
                and_(col.is_not(None), col.in_(converted))
                if is_nullable
                else col.in_(converted)
            )
        if op == "gt":
            return col > converted
        if op == "gte":
            return col >= converted
        if op == "lt":
            return col < converted
        if op == "lte":
            return col <= converted

        raise ValueError(f"Unsupported DSL operator: {op}")

    def _compile_boolean_expr(
        self,
        expr: ColumnElement[bool],
        op: str,
        val: Any,
    ) -> ColumnElement[bool]:
        if op == "in":
            choices = {bool(v) for v in val}
            if choices == {True, False}:
                return expr.is_not(None)
            target = next(iter(choices))
            return expr if target else ~expr
        target = bool(val)
        if op == "eq":
            return expr if target else ~expr
        if op == "ne":
            return ~expr if target else expr
        raise ValueError(f"Unsupported boolean operator: {op}")

    def _compile_datetime_condition(
        self,
        col: ColumnElement[Any],
        op: str,
        val: Any,
    ) -> ColumnElement[bool]:
        if op == "is_null":
            return col.is_(None) if val in (True, None) else col.is_not(None)
        if op == "in":
            bounds = [_parse_bound_datetime(item, is_upper=False) for item in val]
            return col.in_(bounds)
        if op == "eq" and _is_pure_date_input(val):
            start_dt = _parse_bound_datetime(val, is_upper=False)
            end_dt = _parse_bound_datetime(val, is_upper=True)
            return and_(col >= start_dt, col <= end_dt)
        if op == "ne" and _is_pure_date_input(val):
            start_dt = _parse_bound_datetime(val, is_upper=False)
            end_dt = _parse_bound_datetime(val, is_upper=True)
            return or_(col < start_dt, col > end_dt)
        is_upper = op in {"lte", "gt"} and _is_pure_date_input(val)
        dt = _parse_bound_datetime(val, is_upper=is_upper)
        if op == "eq":
            return col == dt
        if op == "ne":
            return col != dt
        if op == "gt":
            return col > dt
        if op == "gte":
            return col >= dt
        if op == "lt":
            return col < dt
        if op == "lte":
            return col <= dt
        raise ValueError(f"Unsupported datetime operator: {op}")

    def _compile_reply_time_condition(self, op: str, val: Any) -> ColumnElement[bool]:
        if op == "in":
            targets = [float(item) for item in val]
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR.in_(targets))
        target = float(val)
        if op == "eq":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR == target)
        if op == "ne":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR != target)
        if op == "gt":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR > target)
        if op == "gte":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR >= target)
        if op == "lt":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR < target)
        if op == "lte":
            return and_(_VALID_REPLY_TIME_CLAUSE, _REPLY_TIME_HOURS_EXPR <= target)
        raise ValueError(f"Unsupported reply_time_hours operator: {op}")

    def _coerce_condition_value(self, field: str, op: str, val: Any) -> Any:
        def _convert_single(item: Any) -> Any:
            if field == "provider":
                return ProviderType(item)
            if field == "location_id":
                return item if isinstance(item, UUID) else UUID(str(item))
            if field in {"rating", "text_length", "day_of_week"}:
                return int(item)
            return str(item)

        if op == "in":
            return [_convert_single(item) for item in val]
        return _convert_single(val)

    def build_filter_clauses(self, filters: ReviewFilterParams) -> list[ColumnElement[bool]]:
        """Compile ReviewFilterParams into SQLAlchemy WHERE predicates."""
        return self._build_filter_clauses(filters)

    def compile_group(self, group: ReviewFilterGroup) -> ColumnElement[bool] | None:
        """Compile a recursive ReviewFilterGroup DSL tree into a SQLAlchemy predicate."""
        return self._compile_group(group)

    def _compile_group(self, group: ReviewFilterGroup) -> ColumnElement[bool] | None:
        parts: list[ColumnElement[bool]] = [
            self._compile_condition(cond) for cond in group.conditions
        ]
        for child in group.groups:
            compiled_child = self._compile_group(child)
            if compiled_child is not None:
                parts.append(compiled_child)

        if not parts:
            return None
        if group.operator == "and":
            return and_(*parts)
        if group.operator == "or":
            return or_(*parts)
        if group.operator == "not":
            return not_(and_(*parts))
        raise ValueError(f"Unsupported logical operator: {group.operator}")

    def _build_order_by(
        self,
        sort_by: ReviewSortField,
        sort_order: SortOrder,
    ) -> list[Any]:
        expr_map: dict[ReviewSortField, tuple[ColumnElement[Any], bool]] = {
            "published_at": (Review.published_at, True),
            "updated_at": (Review.updated_at, False),
            "rating": (Review.rating, False),
            "text_length": (_TEXT_LENGTH_EXPR, False),
            "official_reply_at": (_REPLY_AT_EXPR, True),
            "first_seen_at": (Review.fetched_at, False),
        }
        primary_col, nullable = expr_map[sort_by]
        ordered = primary_col.desc() if sort_order == "desc" else primary_col.asc()
        if nullable:
            ordered = ordered.nulls_last()
        tiebreaker = Review.id.desc() if sort_order == "desc" else Review.id.asc()
        return [ordered, tiebreaker]

    async def _execute_review_query(
        self,
        session: AsyncSession,
        where_clauses: Sequence[ColumnElement[bool]],
        *,
        sort_by: ReviewSortField,
        sort_order: SortOrder,
        limit: int,
        offset: int,
    ) -> tuple[list[ReviewListItem], int, ReviewSliceAggregations]:
        agg_stmt = (
            select(
                func.count(Review.id).label("total"),
                func.avg(Review.rating).label("avg_rating"),
                func.count(Review.id).filter(Review.rating == 1).label("r1"),
                func.count(Review.id).filter(Review.rating == 2).label("r2"),
                func.count(Review.id).filter(Review.rating == 3).label("r3"),
                func.count(Review.id).filter(Review.rating == 4).label("r4"),
                func.count(Review.id).filter(Review.rating == 5).label("r5"),
                func.count(Review.id).filter(_HAS_REPLY_EXPR).label("with_reply_count"),
                func.count(Review.id).filter(_HAS_PHOTOS_EXPR).label("with_photos_count"),
                func.count(Review.id)
                .filter(LocationSource.provider == ProviderType.TWOGIS)
                .label("p_2gis"),
                func.count(Review.id)
                .filter(LocationSource.provider == ProviderType.GOOGLE)
                .label("p_google"),
                func.count(Review.id)
                .filter(LocationSource.provider == ProviderType.YANDEX)
                .label("p_yandex"),
            )
            .select_from(Review)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
        )
        agg_row = (await session.execute(agg_stmt)).one()
        total = int(agg_row.total or 0)
        avg_rating = round(float(agg_row.avg_rating), 2) if agg_row.avg_rating is not None else None
        by_provider: dict[str, int] = {}
        for prov_key, col_name in (
            (ProviderType.TWOGIS.value, "p_2gis"),
            (ProviderType.GOOGLE.value, "p_google"),
            (ProviderType.YANDEX.value, "p_yandex"),
        ):
            cnt = int(getattr(agg_row, col_name) or 0)
            if cnt > 0:
                by_provider[prov_key] = cnt

        aggregations = ReviewSliceAggregations(
            avg_rating=avg_rating,
            rating_counts={
                "1": int(agg_row.r1 or 0),
                "2": int(agg_row.r2 or 0),
                "3": int(agg_row.r3 or 0),
                "4": int(agg_row.r4 or 0),
                "5": int(agg_row.r5 or 0),
            },
            with_reply_count=int(agg_row.with_reply_count or 0),
            with_photos_count=int(agg_row.with_photos_count or 0),
            by_provider=by_provider,
        )

        items_stmt = (
            select(Review, LocationSource, Location, Organization)
            .join(LocationSource, Review.location_source_id == LocationSource.id)
            .join(Location, LocationSource.location_id == Location.id)
            .join(Organization, Location.organization_id == Organization.id)
            .where(*where_clauses)
            .order_by(*self._build_order_by(sort_by, sort_order))
            .limit(limit)
            .offset(offset)
        )
        rows = (await session.execute(items_stmt)).all()
        items = [_map_review_item(row[0], row[1], row[2], row[3]) for row in rows]
        return items, total, aggregations

    async def search_reviews(self, filters: ReviewFilterParams) -> ReviewSearchResponse:
        """Execute universal parameterized filtering with single-query slice aggregations."""
        where_clauses = self._build_filter_clauses(filters)
        async with self.session_factory() as session:
            items, total, aggregations = await self._execute_review_query(
                session,
                where_clauses,
                sort_by=filters.sort_by,
                sort_order=filters.sort_order,
                limit=filters.limit,
                offset=filters.offset,
            )
        return ReviewSearchResponse(
            total=total,
            limit=filters.limit,
            offset=filters.offset,
            items=items,
            aggregations=aggregations,
        )

    async def search_reviews_dsl(self, request: ReviewSearchRequest) -> ReviewSearchResponse:
        """Compile a recursive boolean DSL filter tree and return matching reviews + slice."""
        where_clauses: list[ColumnElement[bool]] = []
        compiled = self._compile_group(request.filter)
        if compiled is not None:
            where_clauses.append(compiled)
        if not _tree_references_field(request.filter, "is_deleted"):
            where_clauses.append(Review.is_deleted_at_source.is_(False))

        async with self.session_factory() as session:
            items, total, aggregations = await self._execute_review_query(
                session,
                where_clauses,
                sort_by=request.sort_by,
                sort_order=request.sort_order,
                limit=request.limit,
                offset=request.offset,
            )
        return ReviewSearchResponse(
            total=total,
            limit=request.limit,
            offset=request.offset,
            items=items,
            aggregations=aggregations,
        )

    async def get_review_detail(self, review_id: UUID) -> ReviewDetailResponse:
        """Fetch full review card details including extracted_details and edit history."""
        async with self.session_factory() as session:
            stmt = (
                select(Review, LocationSource, Location, Organization)
                .join(LocationSource, Review.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .join(Organization, Location.organization_id == Organization.id)
                .where(Review.id == review_id)
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                raise ValueError(f"Review {review_id} was not found.")

            review, source, location, organization = row
            history_stmt = (
                select(ReviewHistory)
                .where(ReviewHistory.review_id == review.id)
                .order_by(ReviewHistory.recorded_at.asc(), ReviewHistory.id.asc())
            )
            history_rows = (await session.execute(history_stmt)).scalars().all()

        base = _map_review_item(review, source, location, organization)
        raw_payload = review.raw_payload or {}
        extracted = raw_payload.get("extracted_details")
        extracted_details = dict(extracted) if isinstance(extracted, dict) else {}

        return ReviewDetailResponse(
            **base.model_dump(),
            extracted_details=extracted_details,
            history=[
                ReviewHistoryDetailItem(
                    id=entry.id,
                    change_type=entry.change_type.value,
                    changed_fields=list(entry.changed_fields or []),
                    old_rating=entry.old_rating,
                    new_rating=entry.new_rating,
                    old_text=entry.old_text,
                    new_text=entry.new_text,
                    old_official_reply=(
                        dict(entry.old_official_reply)
                        if entry.old_official_reply is not None
                        else None
                    ),
                    new_official_reply=(
                        dict(entry.new_official_reply)
                        if entry.new_official_reply is not None
                        else None
                    ),
                    recorded_at=entry.recorded_at,
                )
                for entry in history_rows
            ],
        )

    def _format_export_row(
        self,
        item: ReviewListItem,
        *,
        raw_text: bool = False,
    ) -> list[Any]:
        reply_text = item.official_reply.text if item.official_reply else ""
        reply_at = (
            item.official_reply.replied_at.isoformat()
            if item.official_reply and item.official_reply.replied_at
            else ""
        )
        values = [
            str(item.id),
            sanitize_spreadsheet_cell(item.organization_name),
            sanitize_spreadsheet_cell(item.location_name),
            item.provider.value,
            sanitize_spreadsheet_cell(item.source_subprovider),
            sanitize_spreadsheet_cell(item.external_review_id),
            item.rating,
            sanitize_spreadsheet_cell(item.author_name),
            sanitize_spreadsheet_cell(item.text),
            item.published_at.isoformat() if item.published_at else "",
            item.edited_at.isoformat() if item.edited_at else "",
            len(item.media),
            bool(item.official_reply),
            sanitize_spreadsheet_cell(reply_text),
            reply_at,
            item.is_deleted_at_source,
            item.first_seen_at.isoformat(),
            item.updated_at.isoformat(),
        ]
        if raw_text:
            return ["" if v is None else str(v) for v in values]
        return values

    async def stream_export_reviews(
        self,
        filters: ReviewFilterParams,
        *,
        export_format: Literal["csv", "jsonl"] = "csv",
        max_rows: int = MAX_EXPORT_ROWS,
        batch_size: int = 500,
    ) -> AsyncIterator[bytes]:
        """Stream filtered reviews in fixed-size database batches for O(1) memory export."""
        capped_limit = max(1, min(max_rows, MAX_EXPORT_ROWS))
        where_clauses = self._build_filter_clauses(filters)
        order_by = self._build_order_by(filters.sort_by, filters.sort_order)

        if export_format == "csv":
            header_buf = io.StringIO()
            csv.writer(header_buf).writerow(_EXPORT_HEADERS)
            yield header_buf.getvalue().encode("utf-8-sig")

        fetched = 0
        async with self.session_factory() as session:
            while fetched < capped_limit:
                chunk_limit = min(batch_size, capped_limit - fetched)
                stmt = (
                    select(Review, LocationSource, Location, Organization)
                    .join(LocationSource, Review.location_source_id == LocationSource.id)
                    .join(Location, LocationSource.location_id == Location.id)
                    .join(Organization, Location.organization_id == Organization.id)
                    .where(*where_clauses)
                    .order_by(*order_by)
                    .limit(chunk_limit)
                    .offset(filters.offset + fetched)
                )
                rows = (await session.execute(stmt)).all()
                if not rows:
                    break

                items = [_map_review_item(r[0], r[1], r[2], r[3]) for r in rows]
                if export_format == "csv":
                    chunk_buf = io.StringIO()
                    writer = csv.writer(chunk_buf)
                    for item in items:
                        writer.writerow(self._format_export_row(item, raw_text=True))
                    yield chunk_buf.getvalue().encode("utf-8")
                else:
                    lines = [
                        json.dumps(item.model_dump(mode="json"), ensure_ascii=False)
                        .replace("\u2028", "\\u2028")
                        .replace("\u2029", "\\u2029")
                        .replace("\u0085", "\\u0085")
                        + "\n"
                        for item in items
                    ]
                    yield "".join(lines).encode("utf-8")

                fetched += len(rows)
                if len(rows) < chunk_limit:
                    break

    async def export_reviews(
        self,
        filters: ReviewFilterParams,
        *,
        export_format: ExportFormat = "csv",
        max_rows: int = MAX_EXPORT_ROWS,
    ) -> tuple[bytes, str, str]:
        """Export filtered reviews (up to 10,000 rows) as CSV, XLSX, JSON, or JSONL bytes."""
        if export_format in {"csv", "jsonl"}:
            chunks = [
                chunk
                async for chunk in self.stream_export_reviews(
                    filters,
                    export_format=export_format,  # type: ignore[arg-type]
                    max_rows=max_rows,
                )
            ]
            media_type = (
                "text/csv; charset=utf-8"
                if export_format == "csv"
                else "application/x-ndjson; charset=utf-8"
            )
            return b"".join(chunks), media_type, f"reviews_export.{export_format}"

        capped_limit = max(1, min(max_rows, MAX_EXPORT_ROWS))
        where_clauses = self._build_filter_clauses(filters)

        async with self.session_factory() as session:
            items_stmt = (
                select(Review, LocationSource, Location, Organization)
                .join(LocationSource, Review.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .join(Organization, Location.organization_id == Organization.id)
                .where(*where_clauses)
                .order_by(*self._build_order_by(filters.sort_by, filters.sort_order))
                .limit(capped_limit)
                .offset(filters.offset)
            )
            rows = (await session.execute(items_stmt)).all()

        items = [_map_review_item(row[0], row[1], row[2], row[3]) for row in rows]

        if export_format == "json":
            payload = json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            return payload, "application/json; charset=utf-8", "reviews_export.json"

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Reviews"
        ws.freeze_panes = "A2"

        header_font = Font(bold=True)
        wrap_alignment = Alignment(wrap_text=True, vertical="top")

        ws.append(_EXPORT_HEADERS)
        for col_idx in range(1, len(_EXPORT_HEADERS) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.alignment = Alignment(vertical="center")

        max_widths = [len(h) for h in _EXPORT_HEADERS]
        for row_idx, item in enumerate(items, start=2):
            row_vals = self._format_export_row(item, raw_text=False)
            ws.append(row_vals)
            for col_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.alignment = wrap_alignment
                val_len = max((len(line) for line in str(val).splitlines()), default=0)
                if val_len > max_widths[col_idx - 1]:
                    max_widths[col_idx - 1] = val_len

        for col_idx, width in enumerate(max_widths, start=1):
            col_letter = get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = min(max(width + 3, 12), 60)

        out = io.BytesIO()
        wb.save(out)
        return (
            out.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "reviews_export.xlsx",
        )

    async def list_organizations(self) -> list[OrganizationListItem]:
        """List all organizations with branch counts."""
        async with self.session_factory() as session:
            stmt = (
                select(
                    Organization,
                    func.count(Location.id).label("branches_count"),
                )
                .outerjoin(Location, Location.organization_id == Organization.id)
                .group_by(Organization.id)
                .order_by(Organization.name.asc())
            )
            rows = (await session.execute(stmt)).all()

        return [
            OrganizationListItem(
                id=org.id,
                name=org.name,
                branches_count=int(cnt or 0),
                created_at=org.created_at,
                updated_at=org.updated_at,
            )
            for org, cnt in rows
        ]

    async def list_locations(
        self,
        *,
        org_id: UUID | None = None,
        org_name: str | None = None,
    ) -> list[LocationResponse]:
        """List locations optionally filtered by organization UUID or name."""
        async with self.session_factory() as session:
            stmt = (
                select(Location)
                .join(Organization, Location.organization_id == Organization.id)
                .options(
                    selectinload(Location.organization),
                    selectinload(Location.sources),
                )
                .order_by(Location.created_at.desc(), Location.name.asc())
            )
            if org_id is not None:
                stmt = stmt.where(Location.organization_id == org_id)
            if org_name and org_name.strip():
                stmt = stmt.where(_ilike_contains(Organization.name, org_name.strip()))
            locations = list((await session.execute(stmt)).scalars().all())
        return [_map_location_response(loc) for loc in locations]

    async def get_location_detail(self, location_id: UUID) -> LocationResponse:
        """Load a single location with attached sources and geo warnings."""
        async with self.session_factory() as session:
            location = await get_location_with_sources(session, location_id)
            if location is None:
                raise ValueError(f"Location {location_id} was not found.")
        return _map_location_response(location)

    async def delete_location(self, location_id: UUID) -> None:
        """Delete a location and cascade its sources, reviews, and history."""
        async with self.session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    delete(Location).where(Location.id == location_id).returning(Location.id)
                )
                deleted_id = result.scalar_one_or_none()
                if deleted_id is None:
                    raise ValueError(f"Location {location_id} was not found.")

    async def ensure_location_exists(self, location_id: UUID) -> LocationResponse:
        """Verify that a location exists and return its summary."""
        return await self.get_location_detail(location_id)

    async def ensure_organization_exists(self, org_identifier: str) -> str:
        """Verify that an organization exists by UUID or name and return its canonical name."""
        name, _, _ = await self.get_organization_sync_targets(org_identifier)
        return name

    async def get_organization_sync_targets(
        self,
        org_identifier: str,
    ) -> tuple[str, list[UUID], list[ProviderType]]:
        """Return canonical org name, branch UUIDs, and attached providers for locking."""
        async with self.session_factory() as session:
            org = await get_organization_with_locations(session, org_identifier)
            if org is None:
                raise ValueError(f"Organization '{org_identifier}' was not found.")
            loc_ids = [loc.id for loc in org.locations]
            providers = list(
                dict.fromkeys(src.provider for loc in org.locations for src in loc.sources)
            )
            return org.name, loc_ids, providers

    async def list_sync_runs(
        self,
        *,
        location_id: UUID | None = None,
        provider: ProviderType | None = None,
        status: SyncStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SyncRunItem], int]:
        """List synchronization runs with optional filters and pagination."""
        filters: list[ColumnElement[bool]] = []
        if location_id is not None:
            filters.append(Location.id == location_id)
        if provider is not None:
            filters.append(LocationSource.provider == provider)
        if status is not None:
            filters.append(SyncRun.status == status)

        async with self.session_factory() as session:
            count_stmt = (
                select(func.count(SyncRun.id))
                .select_from(SyncRun)
                .join(LocationSource, SyncRun.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .where(*filters)
            )
            total = int((await session.execute(count_stmt)).scalar_one())

            items_stmt = (
                select(SyncRun, LocationSource.provider, Location.id, Location.name)
                .join(LocationSource, SyncRun.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .where(*filters)
                .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(items_stmt)).all()

        items = [
            SyncRunItem(
                id=run.id,
                location_source_id=run.location_source_id,
                location_id=loc_id,
                location_name=loc_name,
                provider=prov,
                mode=run.mode,
                status=run.status,
                fetched_count=run.fetched_count,
                inserted_count=run.inserted_count,
                updated_count=run.updated_count,
                deleted_count=run.deleted_count,
                pages_processed=run.pages_processed,
                stop_reason=run.stop_reason,
                error_code=run.error_code,
                error_message=run.error_message,
                duration_ms=run.duration_ms,
                started_at=run.started_at,
                finished_at=run.finished_at,
            )
            for run, prov, loc_id, loc_name in rows
        ]
        return items, total

    async def get_sync_run_detail(self, run_id: UUID) -> SyncRunItem:
        """Load a single synchronization run by UUID."""
        async with self.session_factory() as session:
            stmt = (
                select(SyncRun, LocationSource.provider, Location.id, Location.name)
                .join(LocationSource, SyncRun.location_source_id == LocationSource.id)
                .join(Location, LocationSource.location_id == Location.id)
                .where(SyncRun.id == run_id)
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                raise ValueError(f"Sync run {run_id} was not found.")
        run, prov, loc_id, loc_name = row
        return SyncRunItem(
            id=run.id,
            location_source_id=run.location_source_id,
            location_id=loc_id,
            location_name=loc_name,
            provider=prov,
            mode=run.mode,
            status=run.status,
            fetched_count=run.fetched_count,
            inserted_count=run.inserted_count,
            updated_count=run.updated_count,
            deleted_count=run.deleted_count,
            pages_processed=run.pages_processed,
            stop_reason=run.stop_reason,
            error_code=run.error_code,
            error_message=run.error_message,
            duration_ms=run.duration_ms,
            started_at=run.started_at,
            finished_at=run.finished_at,
        )

    async def check_health(self) -> HealthResponse:
        """Run lightweight DB ping and Alembic revision check without exposing secrets."""
        try:
            async with self.session_factory() as session:
                await session.execute(text("SELECT 1"))
                rev = (
                    await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
                ).scalar_one_or_none()
            return HealthResponse(
                status="ok",
                database="ok",
                alembic_revision=str(rev) if rev else None,
            )
        except Exception:
            return HealthResponse(
                status="degraded",
                database="error",
                alembic_revision=None,
            )

    async def get_doctor_status(self) -> DoctorResponse:
        """Return sanitized diagnostics equivalent to CLI doctor without leaking secrets."""
        parsed_db = urlparse(settings.DATABASE_URL)
        db_target = f"{parsed_db.hostname or 'localhost'}:{parsed_db.port or 5432}"

        checks: list[DoctorCheckItem] = []
        db_status: Literal["ok", "error"] = "error"
        alembic_revision: str | None = None
        records: dict[str, int] = {}

        try:
            async with self.session_factory() as session:
                await session.execute(text("SELECT 1"))
                rev = (
                    await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
                ).scalar_one_or_none()
                org_cnt = int(
                    (await session.execute(select(func.count(Organization.id)))).scalar_one()
                )
                loc_cnt = int((await session.execute(select(func.count(Location.id)))).scalar_one())
                src_cnt = int(
                    (await session.execute(select(func.count(LocationSource.id)))).scalar_one()
                )
                rev_cnt = int((await session.execute(select(func.count(Review.id)))).scalar_one())
            db_status = "ok"
            alembic_revision = str(rev) if rev else None
            records = {
                "organizations": org_cnt,
                "locations": loc_cnt,
                "location_sources": src_cnt,
                "reviews": rev_cnt,
            }
            checks.append(
                DoctorCheckItem(
                    name="PostgreSQL",
                    status="ok",
                    details=f"Connected ({db_target})",
                )
            )
            checks.append(
                DoctorCheckItem(
                    name="Alembic Revision",
                    status="ok" if alembic_revision else "warn",
                    details=alembic_revision or "not initialized",
                )
            )
        except Exception as exc:
            checks.append(
                DoctorCheckItem(
                    name="PostgreSQL",
                    status="fail",
                    details=f"Connection failed ({db_target}: {type(exc).__name__})",
                )
            )

        if settings.TWOGIS_API_KEY and settings.TWOGIS_CATALOG_API_KEY:
            twogis_key_status = "reviews_and_catalog_configured"
            checks.append(
                DoctorCheckItem(
                    name="2GIS API Keys",
                    status="ok",
                    details="Both reviews key and catalog key are configured",
                )
            )
        elif settings.TWOGIS_CATALOG_API_KEY:
            twogis_key_status = "catalog_configured_public_reviews_fallback"
            checks.append(
                DoctorCheckItem(
                    name="2GIS API Keys",
                    status="ok",
                    details="Catalog key configured; using default public reviews key",
                )
            )
        else:
            twogis_key_status = "public_reviews_fallback_only"
            checks.append(
                DoctorCheckItem(
                    name="2GIS API Keys",
                    status="warn",
                    details="TWOGIS_CATALOG_API_KEY not set; using public reviews fallback",
                )
            )

        google_profile = Path(settings.GOOGLE_PLAYWRIGHT_PROFILE_DIR)
        if has_saved_auth_session(google_profile):
            google_auth_status = "authenticated"
            checks.append(
                DoctorCheckItem(
                    name="Google Playwright Profile",
                    status="ok",
                    details="Authenticated session cookies detected",
                )
            )
        else:
            google_auth_status = "anonymous_limited_view"
            checks.append(
                DoctorCheckItem(
                    name="Google Playwright Profile",
                    status="warn",
                    details="Anonymous mode (Limited View caps reviews to 5)",
                )
            )

        yandex_profile = Path(settings.YANDEX_PLAYWRIGHT_PROFILE_DIR)
        if has_yandex_profile_cookies(yandex_profile):
            yandex_profile_status = "cookies_saved"
            checks.append(
                DoctorCheckItem(
                    name="Yandex Playwright Profile",
                    status="ok",
                    details="Persistent profile cookies detected",
                )
            )
        else:
            yandex_profile_status = "fresh_profile"
            checks.append(
                DoctorCheckItem(
                    name="Yandex Playwright Profile",
                    status="ok",
                    details="Fresh profile ready",
                )
            )

        if any(c.status == "fail" for c in checks):
            overall: Literal["ok", "warn", "fail"] = "fail"
        elif any(c.status == "warn" for c in checks):
            overall = "warn"
        else:
            overall = "ok"

        return DoctorResponse(
            status=overall,
            database=db_status,
            alembic_revision=alembic_revision,
            records=records,
            twogis_api_key_status=twogis_key_status,
            google_auth_status=google_auth_status,
            yandex_profile_status=yandex_profile_status,
            checks=checks,
        )
