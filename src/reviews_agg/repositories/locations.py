"""Repository helpers for organizations, locations, and location sources."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from reviews_agg.db.models import Location, LocationSource, Organization
from reviews_agg.providers.base import ResolvedLocationUrl


async def get_or_create_organization(session: AsyncSession, name: str) -> Organization:
    """Find an organization by trimmed name or create a new one."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Organization name must not be empty.")

    stmt = select(Organization).where(func.btrim(Organization.name) == clean_name).limit(1)
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        return existing

    org = Organization(name=clean_name)
    session.add(org)
    await session.flush()
    return org


async def create_location(
    session: AsyncSession,
    organization_id: UUID,
    name: str,
    address: str | None = None,
) -> Location:
    """Create a physical location belonging to an organization."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Location name must not be empty.")
    clean_address = address.strip() if address and address.strip() else None

    location = Location(
        organization_id=organization_id,
        name=clean_name,
        address=clean_address,
    )
    session.add(location)
    await session.flush()
    return location


async def upsert_location_source(
    session: AsyncSession,
    location_id: UUID,
    resolved: ResolvedLocationUrl,
) -> LocationSource:
    """Create or update a provider source attached to a location."""
    stmt = select(LocationSource).where(
        LocationSource.location_id == location_id,
        LocationSource.provider == resolved.provider,
    )
    source = (await session.execute(stmt)).scalar_one_or_none()

    if source is not None:
        source.raw_url = resolved.raw_url
        source.canonical_url = resolved.canonical_url
        source.external_place_id = resolved.external_place_id
        if resolved.latitude is not None:
            source.latitude = resolved.latitude
        if resolved.longitude is not None:
            source.longitude = resolved.longitude
        await session.flush()
        return source

    source = LocationSource(
        location_id=location_id,
        provider=resolved.provider,
        raw_url=resolved.raw_url,
        canonical_url=resolved.canonical_url,
        external_place_id=resolved.external_place_id,
        latitude=resolved.latitude,
        longitude=resolved.longitude,
    )
    session.add(source)
    await session.flush()
    return source


async def get_location_with_sources(
    session: AsyncSession,
    location_id: UUID,
) -> Location | None:
    """Load a location together with its organization and provider sources."""
    stmt = (
        select(Location)
        .where(Location.id == location_id)
        .options(
            selectinload(Location.organization),
            selectinload(Location.sources),
        )
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_locations(session: AsyncSession) -> list[Location]:
    """List all locations with preloaded organization and provider sources."""
    stmt = (
        select(Location)
        .options(
            selectinload(Location.organization),
            selectinload(Location.sources),
        )
        .order_by(Location.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_organization_with_locations(
    session: AsyncSession,
    org_identifier: str,
) -> Organization | None:
    """Load an organization by UUID or case-insensitive name with all locations and sources."""
    clean = org_identifier.strip()
    if not clean:
        return None

    try:
        org_uuid = UUID(clean)
    except ValueError:
        org_uuid = None

    condition = (
        Organization.id == org_uuid
        if org_uuid is not None
        else func.lower(func.btrim(Organization.name)) == clean.lower()
    )
    stmt = (
        select(Organization)
        .where(condition)
        .options(selectinload(Organization.locations).selectinload(Location.sources))
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def update_location_aggregates(
    session: AsyncSession,
    location_id: UUID,
    weighted_rating: Decimal | None,
    total_ratings_count: int,
    total_reviews_count: int,
    validation_warnings: list[dict[str, Any]],
) -> None:
    """Persist aggregated rating metrics and validation warnings for a location."""
    stmt = (
        update(Location)
        .where(Location.id == location_id)
        .values(
            weighted_rating=weighted_rating,
            total_ratings_count=total_ratings_count,
            total_reviews_count=total_reviews_count,
            validation_warnings=validation_warnings,
        )
    )
    await session.execute(stmt)
