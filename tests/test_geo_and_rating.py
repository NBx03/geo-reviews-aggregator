"""Unit tests for Haversine geo-validation and weighted rating calculation."""

from decimal import Decimal

import pytest

from reviews_agg.db.models import ProviderType
from reviews_agg.services.geo import check_geo_mismatch, haversine_meters
from reviews_agg.services.rating import calculate_weighted_rating


class TestGeoValidation:
    """Tests for haversine distance and cross-provider geo mismatch checks."""

    def test_haversine_zero_distance(self) -> None:
        assert haversine_meters(55.7558, 37.6173, 55.7558, 37.6173) == pytest.approx(0.0)

    def test_haversine_one_degree_latitude_approx_111km(self) -> None:
        distance = haversine_meters(55.0, 37.0, 56.0, 37.0)
        assert 111_000.0 <= distance <= 111_400.0

    def test_haversine_short_distances_around_200m_and_600m(self) -> None:
        base_lat, base_lon = 54.845000, 83.098000
        # ~0.0018 deg lat ≈ 200 m
        dist_200 = haversine_meters(base_lat, base_lon, base_lat + 0.0018, base_lon)
        assert 190.0 <= dist_200 <= 210.0

        # ~0.0054 deg lat ≈ 600 m
        dist_600 = haversine_meters(base_lat, base_lon, base_lat + 0.0054, base_lon)
        assert 580.0 <= dist_600 <= 620.0

    def test_check_geo_mismatch_within_threshold_returns_empty(self) -> None:
        # ~150 m apart
        coords = {
            ProviderType.TWOGIS: (54.845000, 83.098000),
            ProviderType.GOOGLE: (54.846350, 83.098000),
        }
        warnings = check_geo_mismatch(coords, threshold_meters=400.0)
        assert warnings == []

    def test_check_geo_mismatch_two_points_above_threshold_returns_one_warning(self) -> None:
        # ~650 m apart
        coords = {
            ProviderType.YANDEX: (54.845000, 83.098000),
            ProviderType.GOOGLE: (54.850850, 83.098000),
        }
        warnings = check_geo_mismatch(coords, threshold_meters=400.0)

        assert len(warnings) == 1
        warning = warnings[0]
        assert warning.code == "GEO_MISMATCH"
        assert warning.provider_a == ProviderType.GOOGLE
        assert warning.provider_b == ProviderType.YANDEX
        assert 640.0 <= warning.distance_meters <= 660.0
        assert warning.distance_meters == round(warning.distance_meters, 1)
        assert warning.threshold_meters == 400.0
        assert "google" in warning.message and "yandex" in warning.message

    def test_check_geo_mismatch_three_points_one_outlier_returns_two_warnings(self) -> None:
        # 2GIS and Google are ~100 m apart; Yandex is ~800 m away from both.
        coords = {
            ProviderType.TWOGIS: (54.845000, 83.098000),
            ProviderType.GOOGLE: (54.845900, 83.098000),
            ProviderType.YANDEX: (54.852200, 83.098000),
        }
        warnings = check_geo_mismatch(coords, threshold_meters=400.0)

        assert len(warnings) == 2
        pairs = {(w.provider_a, w.provider_b) for w in warnings}
        assert pairs == {
            (ProviderType.TWOGIS, ProviderType.YANDEX),
            (ProviderType.GOOGLE, ProviderType.YANDEX),
        }


class TestWeightedRating:
    """Tests for calculate_weighted_rating."""

    def test_empty_sources_returns_none_and_zero(self) -> None:
        assert calculate_weighted_rating([]) == (None, 0)

    def test_ignores_none_and_non_positive_counts(self) -> None:
        sources = [
            (None, 100),
            (Decimal("4.8"), None),
            (Decimal("4.9"), 0),
            (4.5, -5),
        ]
        assert calculate_weighted_rating(sources) == (None, 0)

    def test_classic_weighted_calculation(self) -> None:
        sources = [
            (Decimal("5.0"), 100),
            (4.0, 300),
            (None, 50),
            (Decimal("1.0"), 0),
        ]
        rating, total = calculate_weighted_rating(sources)

        assert rating == Decimal("4.25")
        assert total == 400

    def test_rounding_uses_round_half_up(self) -> None:
        # (4.00 * 1 + 4.01 * 1) / 2 = 4.005 -> ROUND_HALF_UP => 4.01 (ROUND_HALF_EVEN => 4.00)
        sources = [
            (Decimal("4.00"), 1),
            (Decimal("4.01"), 1),
        ]
        rating, total = calculate_weighted_rating(sources)

        assert rating == Decimal("4.01")
        assert total == 2
