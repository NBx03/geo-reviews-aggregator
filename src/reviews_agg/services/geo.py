"""Geospatial distance calculation and cross-provider coordinate validation."""

import math
from collections.abc import Mapping
from itertools import combinations

from reviews_agg.db.models import ProviderType
from reviews_agg.schemas.domain import GeoWarning

EARTH_RADIUS_METERS = 6_371_000.0


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance in meters between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_METERS * c


def check_geo_mismatch(
    coords_by_provider: Mapping[ProviderType, tuple[float, float]],
    threshold_meters: float,
) -> list[GeoWarning]:
    """Check all unique provider pairs and emit warnings where distance exceeds threshold."""
    warnings: list[GeoWarning] = []
    sorted_providers = sorted(coords_by_provider.keys(), key=lambda p: p.value)

    for provider_a, provider_b in combinations(sorted_providers, 2):
        lat1, lon1 = coords_by_provider[provider_a]
        lat2, lon2 = coords_by_provider[provider_b]
        distance = haversine_meters(lat1, lon1, lat2, lon2)
        if distance > threshold_meters:
            rounded_distance = round(distance, 1)
            warnings.append(
                GeoWarning(
                    provider_a=provider_a,
                    provider_b=provider_b,
                    distance_meters=rounded_distance,
                    threshold_meters=threshold_meters,
                    message=(
                        f"Geo mismatch between {provider_a.value} and {provider_b.value}: "
                        f"{rounded_distance} m exceeds threshold of {threshold_meters} m"
                    ),
                )
            )

    return warnings
