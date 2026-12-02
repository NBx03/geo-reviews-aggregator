"""Async integration tests for analytics, trends, benchmark, rating-changes, and pivot endpoints."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from reviews_agg.api.app import create_app
from reviews_agg.api.dependencies import get_session_factory
from reviews_agg.config import settings
from reviews_agg.db.models import Organization, ProviderType
from reviews_agg.providers.base import ResolvedLocationUrl
from reviews_agg.repositories import (
    bulk_upsert_reviews,
    create_location,
    create_source_snapshot,
    get_or_create_organization,
    mark_missing_reviews_deleted,
    upsert_location_source,
)
from reviews_agg.schemas.domain import (
    NormalizedReview,
    OfficialReply,
    ReviewFact,
    ReviewPhoto,
    SourceMetadata,
)


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create a per-test NullPool async session factory."""
    test_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        await test_engine.dispose()


async def _cleanup_org(
    factory: async_sessionmaker[AsyncSession],
    org_name: str,
) -> None:
    async with factory() as session:
        async with session.begin():
            await session.execute(delete(Organization).where(Organization.name == org_name))


async def _seed_analytics_dataset(
    factory: async_sessionmaker[AsyncSession],
    org_name: str,
) -> dict[str, str]:
    now_utc = datetime.now(UTC)
    async with factory() as session:
        async with session.begin():
            org = await get_or_create_organization(session, org_name)
            loc_1 = await create_location(
                session, org.id, f"{org_name} — Центр", address="Ленина 1"
            )
            loc_2 = await create_location(session, org.id, f"{org_name} — Север", address="Мира 5")

            src_1_2gis = await upsert_location_source(
                session,
                loc_1.id,
                ResolvedLocationUrl(
                    provider=ProviderType.TWOGIS,
                    raw_url="https://2gis.ru/novosibirsk/firm/70000001888000001",
                    canonical_url="https://2gis.ru/novosibirsk/firm/70000001888000001",
                    external_place_id="70000001888000001",
                ),
            )
            src_1_2gis.rating = Decimal("4.40")
            src_1_2gis.ratings_count = 100
            src_1_2gis.reviews_count = 4
            src_1_2gis.rating_breakdown = {"5": 60, "4": 20, "3": 10, "2": 5, "1": 5}
            src_1_2gis.source_metadata = SourceMetadata(
                average_check_rub=750,
                facts=[
                    ReviewFact(name="Доставка", positive_count=5, negative_count=2, total_count=7)
                ],
            ).model_dump(mode="json")

            src_1_yandex = await upsert_location_source(
                session,
                loc_1.id,
                ResolvedLocationUrl(
                    provider=ProviderType.YANDEX,
                    raw_url="https://yandex.ru/maps/org/888000001/",
                    canonical_url="https://yandex.ru/maps/org/888000001/",
                    external_place_id="888000001",
                ),
            )
            src_1_yandex.rating = Decimal("4.10")
            src_1_yandex.ratings_count = 50
            src_1_yandex.reviews_count = 3
            src_1_yandex.source_metadata = SourceMetadata(
                extra={"sub_ratings_avg": {"Еда": 4.7, "Сервис": 4.2}}
            ).model_dump(mode="json")

            src_2_2gis = await upsert_location_source(
                session,
                loc_2.id,
                ResolvedLocationUrl(
                    provider=ProviderType.TWOGIS,
                    raw_url="https://2gis.ru/novosibirsk/firm/70000001888000002",
                    canonical_url="https://2gis.ru/novosibirsk/firm/70000001888000002",
                    external_place_id="70000001888000002",
                ),
            )
            src_2_2gis.rating = Decimal("4.80")
            src_2_2gis.ratings_count = 80
            src_2_2gis.reviews_count = 1

            snap_1 = await create_source_snapshot(
                session,
                location_source_id=src_1_2gis.id,
                rating=Decimal("4.30"),
                ratings_count=90,
                reviews_count=3,
            )
            snap_1.captured_at = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
            snap_2 = await create_source_snapshot(
                session,
                location_source_id=src_1_2gis.id,
                rating=Decimal("4.40"),
                ratings_count=100,
                reviews_count=4,
            )
            snap_2.captured_at = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)

            # Controlled reply intervals on 2GIS loc_1:
            # - r1: 5★, published 2026-04-10T10:00Z, reply +2h -> 2.0h
            # - r2: 2★, published 2026-04-12T10:00Z, reply +6h -> 6.0h
            # - r3: 5★, published 2026-05-01T10:00Z, reply +10h -> 10.0h (median = 6.0h)
            # - r4: 1★, published now - 48h, NO reply (critical attention + negative unanswered)
            # - r5: 4★, published 2026-05-02T10:00Z, negative interval replied_at < published_at
            await bulk_upsert_reviews(
                session,
                src_1_2gis.id,
                [
                    NormalizedReview(
                        external_review_id="a-2g-1",
                        rating=5,
                        text="Быстрая доставка и свежая рыба",
                        published_at=datetime(2026, 4, 10, 10, 0, tzinfo=UTC),
                        author_name="Анна",
                        photos=[ReviewPhoto(url="https://example.com/1.jpg")],
                        official_reply=OfficialReply(
                            text="Спасибо!",
                            replied_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
                        ),
                    ),
                    NormalizedReview(
                        external_review_id="a-2g-2",
                        rating=2,
                        text="Долгая доставка, рыба была тёплой",
                        published_at=datetime(2026, 4, 12, 10, 0, tzinfo=UTC),
                        author_name="Игорь",
                        official_reply=OfficialReply(
                            text="Извините!",
                            replied_at=datetime(2026, 4, 12, 16, 0, tzinfo=UTC),
                        ),
                    ),
                    NormalizedReview(
                        external_review_id="a-2g-3",
                        rating=5,
                        text="Отличный сервис, вежливый персонал",
                        published_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
                        author_name="Ольга",
                        official_reply=OfficialReply(
                            text="Рады вам!",
                            replied_at=datetime(2026, 5, 1, 20, 0, tzinfo=UTC),
                        ),
                    ),
                    NormalizedReview(
                        external_review_id="a-2g-4-crit",
                        rating=1,
                        text="Ужасный сервис, опоздала доставка на два часа",
                        published_at=now_utc - timedelta(hours=48),
                        author_name="Павел",
                        photos=[ReviewPhoto(url="https://example.com/crit.jpg")],
                    ),
                    NormalizedReview(
                        external_review_id="a-2g-5-bogus",
                        rating=4,
                        text="Хороший рис и роллы",
                        published_at=datetime(2026, 5, 2, 12, 0, tzinfo=UTC),
                        author_name="Света",
                        official_reply=OfficialReply(
                            text="Спасибо!",
                            # Negative interval (before published_at) must be ignored in median
                            replied_at=datetime(2026, 5, 2, 9, 0, tzinfo=UTC),
                        ),
                    ),
                ],
            )

            # Yandex loc_1 reviews (0 replies -> 0% response rate; 3★ unanswered; upgrade/downgrade)
            await bulk_upsert_reviews(
                session,
                src_1_yandex.id,
                [
                    NormalizedReview(
                        external_review_id="a-yx-up",
                        rating=1,
                        text="Сначала не понравилось",
                        published_at=now_utc - timedelta(hours=12),
                        author_name="Виктор",
                    ),
                    NormalizedReview(
                        external_review_id="a-yx-down",
                        rating=5,
                        text="Сначала всё было супер",
                        published_at=datetime(2026, 4, 15, 14, 0, tzinfo=UTC),
                        author_name="Мария",
                    ),
                    NormalizedReview(
                        external_review_id="a-yx-text",
                        rating=3,
                        text="Обычная доставка",
                        published_at=now_utc - timedelta(hours=6),
                        author_name="Нина",
                    ),
                    NormalizedReview(
                        external_review_id="a-yx-del",
                        rating=2,
                        text="Удалённый отзыв",
                        published_at=datetime(2026, 4, 20, 14, 0, tzinfo=UTC),
                        author_name="Денис",
                    ),
                ],
            )
            # Trigger rating upgrade (1 -> 5), downgrade (5 -> 2), and text-only edit
            await bulk_upsert_reviews(
                session,
                src_1_yandex.id,
                [
                    NormalizedReview(
                        external_review_id="a-yx-up",
                        rating=5,
                        text="Исправили ситуацию, спасибо!",
                        published_at=now_utc - timedelta(hours=12),
                        author_name="Виктор",
                    ),
                    NormalizedReview(
                        external_review_id="a-yx-down",
                        rating=2,
                        text="Качество упало, сервис слабый",
                        published_at=datetime(2026, 4, 15, 14, 0, tzinfo=UTC),
                        author_name="Мария",
                    ),
                    NormalizedReview(
                        external_review_id="a-yx-text",
                        rating=3,
                        text="Обычная доставка, но рыба нормальная",
                        published_at=now_utc - timedelta(hours=6),
                        author_name="Нина",
                    ),
                ],
            )
            # Soft-delete a-yx-del
            await mark_missing_reviews_deleted(
                session,
                src_1_yandex.id,
                {"a-yx-up", "a-yx-down", "a-yx-text"},
            )

            # 2GIS loc_2 review
            await bulk_upsert_reviews(
                session,
                src_2_2gis.id,
                [
                    NormalizedReview(
                        external_review_id="a-2g-loc2-1",
                        rating=5,
                        text="Прекрасная рыба и быстрая доставка",
                        published_at=datetime(2026, 5, 10, 11, 0, tzinfo=UTC),
                        author_name="Кирилл",
                    ),
                ],
            )

    return {
        "org_id": str(org.id),
        "org_name": org_name,
        "loc_1_id": str(loc_1.id),
        "loc_2_id": str(loc_2.id),
    }


async def test_location_insights_endpoint(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Insights API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ok_resp = await client.get(f"/api/v1/locations/{ids['loc_1_id']}/insights")
            assert ok_resp.status_code == 200
            data = ok_resp.json()
            assert data["organization_name"] == org_name
            assert data["average_check_rub"] == 750
            assert len(data["sources"]) == 2
            assert len(data["facts"]) == 1

            not_found = await client.get(f"/api/v1/locations/{uuid4()}/insights")
            assert not_found.status_code == 404
            assert not_found.json()["error_code"] == "NOT_FOUND"
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_trends_endpoint_with_snapshots(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Trends API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(
                "/api/v1/analytics/trends",
                params={
                    "location_id": ids["loc_1_id"],
                    "granularity": "month",
                    "split_by_provider": "true",
                    "date_from": "2026-04-01",
                    "date_to": "2026-05-31",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["granularity"] == "month"
            assert data["split_by_provider"] is True
            assert len(data["snapshot_series"]) == 2

            april_2gis = next(
                b
                for b in data["buckets"]
                if b["period_start"] == "2026-04-01" and b["provider"] == "2gis"
            )
            assert april_2gis["reviews_count"] == 2
            assert april_2gis["avg_rating"] == 3.5
            assert april_2gis["negative_count"] == 1
            assert april_2gis["positive_count"] == 1
            assert april_2gis["reply_rate_pct"] == 100.0
            assert april_2gis["with_photos_count"] == 1
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_benchmark_provider_and_location(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Benchmark API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Provider benchmark for loc_1
            prov_resp = await client.get(
                "/api/v1/analytics/benchmark",
                params={"location_id": ids["loc_1_id"], "group_by": "provider"},
            )
            assert prov_resp.status_code == 200
            rows_by_key = {r["key"]: r for r in prov_resp.json()["rows"]}

            # 2GIS has 5 reviews, 4 replied (80%), 2 negative (r2 replied, r4 unanswered -> 50%)
            # Valid reply intervals: 2.0h, 6.0h, 10.0h (negative -3h bogus ignored!) -> median 6.0h
            row_2gis = rows_by_key["2gis"]
            assert row_2gis["reviews_count"] == 5
            assert row_2gis["response_rate_pct"] == 80.0
            assert row_2gis["negative_response_rate_pct"] == 50.0
            assert row_2gis["median_reply_time_hours"] == 6.0
            assert row_2gis["avg_check_rub"] == 750
            assert float(row_2gis["official_rating"]) == 4.4

            row_yandex = rows_by_key["yandex"]
            assert row_yandex["reviews_count"] == 3
            assert row_yandex["response_rate_pct"] == 0.0
            assert row_yandex["negative_response_rate_pct"] == 0.0
            assert row_yandex["median_reply_time_hours"] is None
            assert row_yandex["sub_ratings_avg"] == {"Еда": 4.7, "Сервис": 4.2}

            # Location benchmark across the org
            loc_resp = await client.get(
                "/api/v1/analytics/benchmark",
                params={"org_id": ids["org_id"], "group_by": "location"},
            )
            assert loc_resp.status_code == 200
            loc_keys = {r["key"]: r for r in loc_resp.json()["rows"]}
            assert ids["loc_1_id"] in loc_keys
            assert ids["loc_2_id"] in loc_keys
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_rating_changes_endpoint(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Rating Changes API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            all_resp = await client.get(
                "/api/v1/analytics/rating-changes",
                params={"org_id": ids["org_id"], "direction": "all"},
            )
            assert all_resp.status_code == 200
            data = all_resp.json()
            assert data["summary"]["upgrades_count"] == 1
            assert data["summary"]["downgrades_count"] == 1
            assert data["summary"]["text_only_edits_count"] == 1
            assert data["summary"]["deleted_count"] == 1
            # Deltas: +4 and -3 -> avg = 0.5
            assert data["summary"]["avg_rating_delta"] == 0.5
            assert data["total"] == 4

            up_resp = await client.get(
                "/api/v1/analytics/rating-changes",
                params={"org_id": ids["org_id"], "direction": "upgrade"},
            )
            assert up_resp.status_code == 200
            assert up_resp.json()["total"] == 1
            assert up_resp.json()["items"][0]["old_rating"] == 1
            assert up_resp.json()["items"][0]["new_rating"] == 5
            assert up_resp.json()["items"][0]["rating_delta"] == 4

            del_resp = await client.get(
                "/api/v1/analytics/rating-changes",
                params={"org_id": ids["org_id"], "direction": "deleted"},
            )
            assert del_resp.status_code == 200
            assert del_resp.json()["total"] == 1
            assert del_resp.json()["items"][0]["change_type"] == "deleted"
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_attention_queue_and_keywords_endpoints(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Attention Keywords API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            att_resp = await client.get(
                "/api/v1/analytics/attention",
                params={"org_id": ids["org_id"], "sort_by": "priority"},
            )
            assert att_resp.status_code == 200
            att_data = att_resp.json()
            # Unanswered 1-3★ active: a-2g-4-crit (1★), a-yx-down (2★), a-yx-text (3★)
            assert att_data["summary"]["total_attention"] == 3
            assert att_data["summary"]["critical_1_star_count"] == 1
            assert att_data["summary"]["avg_wait_hours"] is not None
            assert [item["rating"] for item in att_data["items"]] == [1, 2, 3]
            assert att_data["items"][0]["overdue_hours"] >= 47.9

            kw_resp = await client.get(
                "/api/v1/analytics/keywords",
                params={
                    "org_id": ids["org_id"],
                    "keywords": "доставка,рыба,сервис",
                },
            )
            assert kw_resp.status_code == 200
            kw_data = kw_resp.json()
            assert kw_data["total_reviews_in_slice"] == 9
            by_kw = {item["keyword"]: item for item in kw_data["items"]}
            # "доставка": a-2g-1 (5★), a-2g-2 (2★), a-2g-4-crit (1★), a-yx-text (3★), loc2-1 (5★)
            assert by_kw["доставка"]["mentions_count"] == 5
            assert by_kw["доставка"]["positive_count"] == 2
            assert by_kw["доставка"]["neutral_count"] == 1
            assert by_kw["доставка"]["negative_count"] == 2
            assert len(by_kw["доставка"]["sample_negative_snippets"]) == 2

            # Too many keywords -> 422
            too_many = ",".join(f"w{i}" for i in range(21))
            bad_kw = await client.get(
                "/api/v1/analytics/keywords",
                params={"org_id": ids["org_id"], "keywords": too_many},
            )
            assert bad_kw.status_code == 422
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_pivot_endpoint_and_validation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Analytics Pivot API {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_analytics_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pivot_resp = await client.post(
                "/api/v1/analytics/pivot",
                json={
                    "filter": {
                        "operator": "and",
                        "conditions": [
                            {"field": "org_name", "op": "eq", "value": org_name},
                        ],
                        "groups": [
                            {
                                "operator": "or",
                                "conditions": [
                                    {"field": "provider", "op": "eq", "value": "2gis"},
                                    {"field": "provider", "op": "eq", "value": "yandex"},
                                ],
                                "groups": [],
                            }
                        ],
                    },
                    "group_by": ["provider", "has_photos"],
                    "sort_by": "reviews_count",
                    "sort_order": "desc",
                    "limit": 20,
                },
            )
            assert pivot_resp.status_code == 200
            data = pivot_resp.json()
            assert data["total_matching_reviews"] == 9
            assert any(
                b["dimensions"] == {"provider": "2gis", "has_photos": True}
                and b["reviews_count"] == 2
                for b in data["buckets"]
            )

            # Day of week dimension
            dow_resp = await client.post(
                "/api/v1/analytics/pivot",
                json={
                    "filter": {
                        "operator": "and",
                        "conditions": [
                            {"field": "location_id", "op": "eq", "value": ids["loc_1_id"]},
                        ],
                    },
                    "group_by": ["provider", "day_of_week"],
                    "sort_by": "dimension",
                    "sort_order": "asc",
                },
            )
            assert dow_resp.status_code == 200
            assert all(
                b["dimensions"]["day_of_week"] in {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
                for b in dow_resp.json()["buckets"]
            )

            # >2 dimensions -> 422
            too_many_dims = await client.post(
                "/api/v1/analytics/pivot",
                json={"group_by": ["provider", "has_photos", "rating"]},
            )
            assert too_many_dims.status_code == 422

            # Duplicate dimensions -> 422
            dup_dims = await client.post(
                "/api/v1/analytics/pivot",
                json={"group_by": ["provider", "provider"]},
            )
            assert dup_dims.status_code == 422
    finally:
        await _cleanup_org(session_factory, org_name)
