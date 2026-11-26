"""Smoke tests for ORM metadata schema and constraints."""

from sqlalchemy import UniqueConstraint

from reviews_agg.db import Base, models  # noqa: F401


def test_all_tables_registered_in_metadata() -> None:
    """Verify all 5 expected tables are present in SQLAlchemy metadata."""
    expected_tables = {
        "organizations",
        "locations",
        "location_sources",
        "reviews",
        "sync_runs",
    }
    assert expected_tables.issubset(Base.metadata.tables.keys())


def test_key_unique_constraints_present() -> None:
    """Verify key unique constraints exist on location_sources and reviews."""
    location_sources_table = Base.metadata.tables["location_sources"]
    location_source_uqs = {
        c.name for c in location_sources_table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_location_source_provider" in location_source_uqs

    reviews_table = Base.metadata.tables["reviews"]
    reviews_uqs = {
        c.name for c in reviews_table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_reviews_source_external_id" in reviews_uqs
