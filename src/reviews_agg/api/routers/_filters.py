"""Shared query parameter parsing helpers for review and analytics routers."""

from typing import Annotated
from uuid import UUID

from fastapi import HTTPException, Query, status
from pydantic import ValidationError

from reviews_agg.db.models import ProviderType
from reviews_agg.schemas.api import AnalyticsFilterParams


def split_csv_values(raw_values: list[str] | None) -> list[str] | None:
    """Flatten repeated and comma-separated query parameter values."""
    if not raw_values:
        return None
    parts: list[str] = []
    for item in raw_values:
        for chunk in item.split(","):
            cleaned = chunk.strip()
            if cleaned:
                parts.append(cleaned)
    return parts or None


def parse_providers(raw_values: list[str] | None) -> list[ProviderType] | None:
    """Parse provider query parameters into ProviderType enums."""
    parts = split_csv_values(raw_values)
    if parts is None:
        return None
    try:
        return [ProviderType(p) for p in parts]
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid provider value in {parts!r}. Allowed: 2gis, google, yandex.",
        ) from exc


def parse_uuids(raw_values: list[str] | None) -> list[UUID] | None:
    """Parse UUID query parameters supporting repeated and comma-separated inputs."""
    parts = split_csv_values(raw_values)
    if parts is None:
        return None
    try:
        return [UUID(val) for val in parts]
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid UUID value in {parts!r}.",
        ) from exc


def parse_ratings(raw_values: list[str] | None) -> list[int] | None:
    """Parse star ratings 1..5 from repeated or comma-separated query values."""
    parts = split_csv_values(raw_values)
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


def parse_days_of_week(raw_values: list[str] | None) -> list[int] | None:
    """Parse ISO weekdays (1=Mon .. 7=Sun) from repeated or comma-separated query values."""
    parts = split_csv_values(raw_values)
    if parts is None:
        return None
    parsed: list[int] = []
    for item in parts:
        try:
            day_val = int(item)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid day_of_week '{item}'; expected integer 1..7.",
            ) from exc
        if day_val < 1 or day_val > 7:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"day_of_week '{day_val}' must be between 1 and 7.",
            )
        parsed.append(day_val)
    return parsed


def analytics_filters_dep(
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
    date_from: Annotated[
        str | None,
        Query(description="UTC start date or datetime (YYYY-MM-DD -> 00:00:00Z)."),
    ] = None,
    date_to: Annotated[
        str | None,
        Query(description="UTC end date or datetime (YYYY-MM-DD -> 23:59:59.999999Z)."),
    ] = None,
) -> AnalyticsFilterParams:
    """FastAPI dependency constructing validated AnalyticsFilterParams."""
    try:
        return AnalyticsFilterParams(
            org_id=org_id,
            org_name=org_name,
            location_ids=parse_uuids(location_id),
            providers=parse_providers(provider),
            date_from=date_from,
            date_to=date_to,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
