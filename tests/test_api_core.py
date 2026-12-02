"""Async integration tests for the FastAPI core, filtering, boolean DSL, exports, and CLI."""

import csv
import io
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import openpyxl
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from reviews_agg.api.app import create_app
from reviews_agg.api.dependencies import get_session_factory, get_sync_service
from reviews_agg.cli import app as cli_app
from reviews_agg.config import settings
from reviews_agg.db.models import Organization, ProviderType, SyncMode, SyncStatus
from reviews_agg.providers.base import BaseReviewProvider, ResolvedLocationUrl
from reviews_agg.repositories import (
    bulk_upsert_reviews,
    create_location,
    create_sync_run,
    get_or_create_organization,
    mark_missing_reviews_deleted,
    upsert_location_source,
)
from reviews_agg.schemas.domain import (
    AuthorMeta,
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewPhoto,
)
from reviews_agg.services.sync_service import SyncService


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


class _StubSyncProvider(BaseReviewProvider):
    def __init__(self, provider: ProviderType) -> None:
        self.provider = provider

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        return ProviderFetchResult(
            summary=NormalizedSummary(
                provider=self.provider,
                external_place_id=external_place_id,
                canonical_url=canonical_url,
                rating=Decimal("4.6"),
                ratings_count=20,
                reviews_count=2,
            ),
            reviews=[
                NormalizedReview(
                    external_review_id=f"{self.provider.value}-stub-1",
                    rating=5,
                    text="Отличный сервис и свежие роллы",
                    published_at=datetime(2026, 6, 15, 10, 0, tzinfo=UTC),
                    author_name="Тест Клиент",
                ),
            ],
        )


async def _seed_rich_test_dataset(
    factory: async_sessionmaker[AsyncSession],
    org_name: str,
) -> dict[str, str]:
    """Seed an isolated organization with 2GIS, Google, and Yandex reviews across edge cases."""
    async with factory() as session:
        async with session.begin():
            org = await get_or_create_organization(session, org_name)
            loc = await create_location(
                session,
                org.id,
                f"{org_name} — Центр",
                address="Красный проспект, 10",
            )
            src_2gis = await upsert_location_source(
                session,
                loc.id,
                ResolvedLocationUrl(
                    provider=ProviderType.TWOGIS,
                    raw_url="https://2gis.ru/novosibirsk/firm/70000001999000001",
                    canonical_url="https://2gis.ru/novosibirsk/firm/70000001999000001",
                    external_place_id="70000001999000001",
                    latitude=55.030199,
                    longitude=82.920430,
                ),
            )
            src_google = await upsert_location_source(
                session,
                loc.id,
                ResolvedLocationUrl(
                    provider=ProviderType.GOOGLE,
                    raw_url="https://www.google.com/maps?cid=15860386367886747232",
                    canonical_url="https://www.google.com/maps?cid=15860386367886747232",
                    external_place_id="cid:15860386367886747232",
                    latitude=55.030250,
                    longitude=82.920500,
                ),
            )
            src_yandex = await upsert_location_source(
                session,
                loc.id,
                ResolvedLocationUrl(
                    provider=ProviderType.YANDEX,
                    raw_url="https://yandex.ru/maps/org/999000001/",
                    canonical_url="https://yandex.ru/maps/org/999000001/",
                    external_place_id="999000001",
                    latitude=55.030300,
                    longitude=82.920600,
                ),
            )

            # 2GIS reviews: rating 3, rating 1 unanswered, edited review, flamp subprovider, formula
            await bulk_upsert_reviews(
                session,
                src_2gis.id,
                [
                    NormalizedReview(
                        external_review_id="2gis-r3",
                        rating=3,
                        text="Нормально, но ожидание заказа составило почти час",
                        published_at=datetime(2026, 5, 10, 14, 0, tzinfo=UTC),
                        author_name="Олег",
                        author_meta=AuthorMeta(source_platform="2gis"),
                        official_reply=OfficialReply(
                            text="Спасибо за обратную связь!",
                            replied_at=datetime(2026, 5, 11, 9, 0, tzinfo=UTC),
                            author_name="Администратор",
                        ),
                    ),
                    NormalizedReview(
                        external_review_id="2gis-r1-unanswered",
                        rating=1,
                        text="=CMD('calc') Перепутали заказ и не положили соус",
                        published_at=datetime(2026, 4, 5, 12, 0, tzinfo=UTC),
                        author_name="Марина",
                        author_meta=AuthorMeta(source_platform="flamp"),
                        raw_payload={"extracted_details": {"source_note": "flamp_import"}},
                    ),
                    NormalizedReview(
                        external_review_id="2gis-r2-spam",
                        rating=2,
                        text="Реклама и спам про акции",
                        published_at=datetime(2026, 4, 1, 8, 0, tzinfo=UTC),
                        author_name="Бот",
                        author_meta=AuthorMeta(source_platform="2gis"),
                    ),
                    NormalizedReview(
                        external_review_id="2gis-to-delete",
                        rating=2,
                        text="Удалённый на площадке отзыв",
                        published_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
                        author_name="Иван",
                        author_meta=AuthorMeta(source_platform="2gis"),
                    ),
                ],
            )
            # Trigger edit history on 2gis-r1-unanswered (text/rating change)
            await bulk_upsert_reviews(
                session,
                src_2gis.id,
                [
                    NormalizedReview(
                        external_review_id="2gis-r1-unanswered",
                        rating=2,
                        text="=CMD('calc') Исправленный отзыв: привезли с задержкой",
                        published_at=datetime(2026, 4, 5, 12, 0, tzinfo=UTC),
                        author_name="Марина",
                        author_meta=AuthorMeta(source_platform="flamp"),
                        raw_payload={"extracted_details": {"source_note": "flamp_import"}},
                    ),
                ],
            )
            # Soft-delete 2gis-to-delete
            await mark_missing_reviews_deleted(
                session,
                src_2gis.id,
                {"2gis-r3", "2gis-r1-unanswered", "2gis-r2-spam"},
            )

            # Google reviews: with photos, no text
            await bulk_upsert_reviews(
                session,
                src_google.id,
                [
                    NormalizedReview(
                        external_review_id="google-photo-5",
                        rating=5,
                        text="Очень вкусный рамен и красивая подача в зале, рекомендую всем!",
                        published_at=datetime(2026, 6, 1, 18, 30, tzinfo=UTC),
                        author_name="Alice",
                        author_meta=AuthorMeta(source_platform="google"),
                        photos=[
                            ReviewPhoto(
                                url="https://example.com/photo1.jpg",
                                preview_url="https://example.com/photo1_sm.jpg",
                            )
                        ],
                    ),
                    NormalizedReview(
                        external_review_id="google-notext-4",
                        rating=4,
                        text=None,
                        published_at=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
                        author_name="Bob",
                        author_meta=AuthorMeta(source_platform="google"),
                    ),
                ],
            )

            # Yandex reviews: start of year, end of year, previous year, delivery with photo
            await bulk_upsert_reviews(
                session,
                src_yandex.id,
                [
                    NormalizedReview(
                        external_review_id="yandex-jan-1",
                        rating=5,
                        text="Новогодняя доставка сработала быстро и горячо",
                        published_at=datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
                        author_name="Дмитрий",
                        author_meta=AuthorMeta(source_platform="yandex"),
                        photos=[ReviewPhoto(url="https://example.com/yandex_jan.jpg")],
                    ),
                    NormalizedReview(
                        external_review_id="yandex-dec-31",
                        rating=4,
                        text="Курьер приехал вовремя, доставка супер",
                        published_at=datetime(2026, 12, 31, 23, 50, tzinfo=UTC),
                        author_name="Елена",
                        author_meta=AuthorMeta(source_platform="yandex"),
                        photos=[ReviewPhoto(url="https://example.com/yandex_dec.jpg")],
                    ),
                    NormalizedReview(
                        external_review_id="yandex-prev-year",
                        rating=5,
                        text="Прошлогодний отзыв вне диапазона 2026",
                        published_at=datetime(2025, 12, 31, 23, 59, tzinfo=UTC),
                        author_name="Сергей",
                        author_meta=AuthorMeta(source_platform="yandex"),
                    ),
                ],
            )

            await create_sync_run(
                session,
                location_source_id=src_2gis.id,
                mode=SyncMode.DELTA,
                status=SyncStatus.SUCCESS,
                fetched_count=4,
                inserted_count=4,
                duration_ms=120,
                started_at=datetime.now(UTC) - timedelta(seconds=1),
                finished_at=datetime.now(UTC),
            )

    return {
        "org_id": str(org.id),
        "org_name": org_name,
        "location_id": str(loc.id),
    }


async def test_health_and_doctor_endpoints(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        assert "X-Process-Time-Ms" in health_resp.headers
        health_data = health_resp.json()
        assert health_data["status"] == "ok"
        assert health_data["database"] == "ok"
        assert health_data["alembic_revision"] is not None

        doctor_resp = await client.get("/api/v1/health/doctor")
        assert doctor_resp.status_code == 200
        doctor_data = doctor_resp.json()
        assert doctor_data["database"] == "ok"
        assert "reviews" in doctor_data["records"]
        serialized = json.dumps(doctor_data)
        assert "postgres:postgres@" not in serialized
        if settings.TWOGIS_CATALOG_API_KEY:
            assert settings.TWOGIS_CATALOG_API_KEY not in serialized


async def test_universal_review_filters_and_aggregations(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test API Filter Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_rich_test_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. 2GIS rating 3 + aggregations
            r_2gis_3 = await client.get(
                "/api/v1/reviews",
                params={"org_name": org_name, "provider": "2gis", "rating": "3"},
            )
            assert r_2gis_3.status_code == 200
            d_2gis_3 = r_2gis_3.json()
            assert d_2gis_3["total"] == 1
            assert d_2gis_3["items"][0]["external_review_id"] == "2gis-r3"
            assert d_2gis_3["aggregations"]["avg_rating"] == 3.0
            assert d_2gis_3["aggregations"]["rating_counts"]["3"] == 1
            assert d_2gis_3["aggregations"]["with_reply_count"] == 1
            assert d_2gis_3["aggregations"]["by_provider"] == {"2gis": 1}

            # 2. Yandex full year 2026-01-01 .. 2026-12-31 (inclusive UTC day boundaries)
            r_yandex_year = await client.get(
                "/api/v1/reviews",
                params={
                    "org_id": ids["org_id"],
                    "provider": "yandex",
                    "date_from": "2026-01-01",
                    "date_to": "2026-12-31",
                },
            )
            assert r_yandex_year.status_code == 200
            d_yandex = r_yandex_year.json()
            assert d_yandex["total"] == 2
            ext_ids = {item["external_review_id"] for item in d_yandex["items"]}
            assert ext_ids == {"yandex-jan-1", "yandex-dec-31"}
            assert d_yandex["aggregations"]["with_photos_count"] == 2

            # 3. Comma-separated providers & ratings + exclude_q + has_reply
            r_combo = await client.get(
                "/api/v1/reviews",
                params={
                    "org_id": ids["org_id"],
                    "provider": "2gis,google",
                    "rating": "1,2",
                    "exclude_q": "спам",
                    "has_reply": "false",
                },
            )
            assert r_combo.status_code == 200
            d_combo = r_combo.json()
            assert d_combo["total"] == 1
            assert d_combo["items"][0]["external_review_id"] == "2gis-r1-unanswered"

            # 4. Repeated query params (?provider=2gis&provider=google&rating=4&rating=5)
            r_repeated = await client.get(
                f"/api/v1/reviews?org_id={ids['org_id']}"
                "&provider=2gis&provider=google&rating=4&rating=5"
                "&has_photos=true&min_text_length=20"
            )
            assert r_repeated.status_code == 200
            d_rep = r_repeated.json()
            assert d_rep["total"] == 1
            assert d_rep["items"][0]["external_review_id"] == "google-photo-5"

            # 5. was_edited=true
            r_edited = await client.get(
                "/api/v1/reviews",
                params={"org_id": ids["org_id"], "was_edited": "true"},
            )
            assert r_edited.status_code == 200
            assert r_edited.json()["total"] == 1
            assert r_edited.json()["items"][0]["external_review_id"] == "2gis-r1-unanswered"

            # 6. is_deleted=deleted
            r_deleted = await client.get(
                "/api/v1/reviews",
                params={"org_id": ids["org_id"], "is_deleted": "deleted"},
            )
            assert r_deleted.status_code == 200
            assert r_deleted.json()["total"] == 1
            assert r_deleted.json()["items"][0]["external_review_id"] == "2gis-to-delete"

            # 7. source_subprovider + pagination + sorting
            r_flamp = await client.get(
                "/api/v1/reviews",
                params={
                    "org_id": ids["org_id"],
                    "source_subprovider": "flamp",
                    "sort_by": "text_length",
                    "sort_order": "desc",
                    "limit": 1,
                    "offset": 0,
                },
            )
            assert r_flamp.status_code == 200
            assert r_flamp.json()["total"] == 1
            assert r_flamp.json()["items"][0]["source_subprovider"] == "flamp"

            # 8. Review detail with history
            edited_id = r_edited.json()["items"][0]["id"]
            r_detail = await client.get(f"/api/v1/reviews/{edited_id}")
            assert r_detail.status_code == 200
            detail = r_detail.json()
            assert detail["location_name"] == f"{org_name} — Центр"
            assert detail["organization_name"] == org_name
            assert detail["extracted_details"]["source_note"] == "flamp_import"
            assert len(detail["history"]) == 1
            assert detail["history"][0]["old_rating"] == 1
            assert detail["history"][0]["new_rating"] == 2
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_boolean_dsl_search_and_validation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test API DSL Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_rich_test_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Nested OR of two AND groups + NOT group
            dsl_payload = {
                "filter": {
                    "operator": "and",
                    "conditions": [
                        {"field": "location_id", "op": "eq", "value": ids["location_id"]},
                    ],
                    "groups": [
                        {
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
                                    "groups": [
                                        {
                                            "operator": "not",
                                            "conditions": [
                                                {
                                                    "field": "text",
                                                    "op": "contains",
                                                    "value": "спам",
                                                }
                                            ],
                                            "groups": [],
                                        }
                                    ],
                                },
                                {
                                    "operator": "and",
                                    "conditions": [
                                        {"field": "provider", "op": "eq", "value": "yandex"},
                                        {"field": "has_photos", "op": "eq", "value": True},
                                        {"field": "text", "op": "contains", "value": "доставк"},
                                        {
                                            "field": "published_at",
                                            "op": "gte",
                                            "value": "2026-01-01",
                                        },
                                        {
                                            "field": "published_at",
                                            "op": "lte",
                                            "value": "2026-12-31",
                                        },
                                    ],
                                    "groups": [],
                                },
                            ],
                        }
                    ],
                },
                "sort_by": "published_at",
                "sort_order": "desc",
                "limit": 20,
                "offset": 0,
            }
            resp = await client.post("/api/v1/reviews/search", json=dsl_payload)
            assert resp.status_code == 200
            data = resp.json()
            assert data["total"] == 3
            assert {i["external_review_id"] for i in data["items"]} == {
                "2gis-r1-unanswered",
                "yandex-jan-1",
                "yandex-dec-31",
            }
            assert data["aggregations"]["by_provider"] == {"2gis": 1, "yandex": 2}

            # Invalid field -> 422
            bad_field = await client.post(
                "/api/v1/reviews/search",
                json={
                    "filter": {
                        "operator": "and",
                        "conditions": [{"field": "raw_payload", "op": "eq", "value": "x"}],
                    }
                },
            )
            assert bad_field.status_code == 422

            # Invalid operator -> 422
            bad_op = await client.post(
                "/api/v1/reviews/search",
                json={
                    "filter": {
                        "operator": "and",
                        "conditions": [{"field": "rating", "op": "regex", "value": "5"}],
                    }
                },
            )
            assert bad_op.status_code == 422

            # Depth > 4 -> 422
            deep = {
                "operator": "and",
                "conditions": [{"field": "rating", "op": "eq", "value": 5}],
                "groups": [],
            }
            for _ in range(4):
                deep = {"operator": "and", "conditions": [], "groups": [deep]}
            bad_depth = await client.post("/api/v1/reviews/search", json={"filter": deep})
            assert bad_depth.status_code == 422
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_review_exports_csv_xlsx_json(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test API Export Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        ids = await _seed_rich_test_dataset(session_factory, org_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # CSV with BOM + formula injection guard
            csv_resp = await client.get(
                "/api/v1/reviews/export",
                params={"org_id": ids["org_id"], "format": "csv"},
            )
            assert csv_resp.status_code == 200
            assert "attachment; filename=\"reviews_export.csv\"" in csv_resp.headers[
                "content-disposition"
            ]
            assert csv_resp.content.startswith(b"\xef\xbb\xbf")
            rows = list(csv.DictReader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            assert len(rows) == 8
            formula_row = next(r for r in rows if r["external_review_id"] == "2gis-r1-unanswered")
            assert formula_row["text"].startswith("'=CMD('calc')")

            # XLSX with bold header, freeze_panes, and formula injection guard
            xlsx_resp = await client.get(
                "/api/v1/reviews/export",
                params={"org_id": ids["org_id"], "format": "xlsx"},
            )
            assert xlsx_resp.status_code == 200
            assert "attachment; filename=\"reviews_export.xlsx\"" in xlsx_resp.headers[
                "content-disposition"
            ]
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
            ws = wb.active
            assert ws is not None
            assert ws.freeze_panes == "A2"
            assert ws["A1"].font.bold is True
            headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
            ext_col = headers.index("external_review_id") + 1
            text_col = headers.index("text") + 1
            xlsx_texts = {
                ws.cell(row=r, column=ext_col).value: ws.cell(row=r, column=text_col).value
                for r in range(2, ws.max_row + 1)
            }
            assert str(xlsx_texts["2gis-r1-unanswered"]).startswith("'=CMD('calc')")

            # JSON export
            json_resp = await client.get(
                "/api/v1/reviews/export",
                params={"org_id": ids["org_id"], "format": "json"},
            )
            assert json_resp.status_code == 200
            exported_items = json_resp.json()
            assert isinstance(exported_items, list)
            assert len(exported_items) == 8
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_locations_crud_add_source_sync_and_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test API CRUD Org {uuid4()}"
    app = create_app()
    fake_sync = SyncService(
        session_factory,
        providers={
            ProviderType.TWOGIS: _StubSyncProvider(ProviderType.TWOGIS),
            ProviderType.YANDEX: _StubSyncProvider(ProviderType.YANDEX),
        },
    )
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_sync_service] = lambda: fake_sync

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Create location with Yandex URL (with coordinates)
            create_resp = await client.post(
                "/api/v1/locations",
                json={
                    "org_name": org_name,
                    "name": f"{org_name} — Филиал 1",
                    "urls": ["https://yandex.ru/maps/org/sample/1122334455/?ll=82.920430,55.030199"],
                    "address": "ул. Ленина, 1",
                },
            )
            assert create_resp.status_code == 201
            loc_data = create_resp.json()
            loc_id = loc_data["id"]
            assert len(loc_data["sources"]) == 1

            # List organizations and locations
            orgs_resp = await client.get("/api/v1/organizations")
            assert orgs_resp.status_code == 200
            assert any(
                o["name"] == org_name and o["branches_count"] == 1
                for o in orgs_resp.json()["items"]
            )

            locs_resp = await client.get("/api/v1/locations", params={"org_name": org_name})
            assert locs_resp.status_code == 200
            assert locs_resp.json()["total"] == 1

            # Attach Google source with distant coordinates -> GEO_MISMATCH warning
            add_src_resp = await client.post(
                f"/api/v1/locations/{loc_id}/sources",
                json={
                    "url": (
                        "https://www.google.com/maps/place/Test/@55.060000,82.960000,17z/"
                        "data=!4m6!3m5!1s0x42dfe6053ac00eed:0xdc1b695ea2566660"
                        "!8m2!3d55.060000!4d82.960000"
                    )
                },
            )
            assert add_src_resp.status_code == 200
            add_src_data = add_src_resp.json()
            assert add_src_data["source"]["provider"] == "google"
            assert len(add_src_data["validation_warnings"]) == 1
            assert add_src_data["validation_warnings"][0]["code"] == "GEO_MISMATCH"

            # Sync location synchronously (yandex stub)
            sync_resp = await client.post(
                f"/api/v1/locations/{loc_id}/sync",
                json={"providers": ["yandex"], "mode": "delta"},
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json()["overall_status"] == "success"

            # Background sync -> 202 Accepted + poll status
            bg_resp = await client.post(
                f"/api/v1/locations/{loc_id}/sync",
                json={"providers": ["yandex"], "mode": "delta", "background": True},
            )
            assert bg_resp.status_code == 202
            task_id = bg_resp.json()["task_id"]
            task_status = await client.get(f"/api/v1/sync-tasks/{task_id}")
            assert task_status.status_code == 200
            assert task_status.json()["status"] in {"pending", "running", "completed"}

            # List sync runs & get run detail
            runs_resp = await client.get(
                "/api/v1/sync-runs",
                params={"location_id": loc_id, "provider": "yandex"},
            )
            assert runs_resp.status_code == 200
            runs_data = runs_resp.json()
            assert runs_data["total"] >= 1
            run_id = runs_data["items"][0]["id"]
            run_detail = await client.get(f"/api/v1/sync-runs/{run_id}")
            assert run_detail.status_code == 200
            assert run_detail.json()["id"] == run_id

            # Organization summary
            summary_resp = await client.get(f"/api/v1/organizations/{org_name}/summary")
            assert summary_resp.status_code == 200
            assert summary_resp.json()["organization_name"] == org_name

            # Delete location -> 204
            del_resp = await client.delete(f"/api/v1/locations/{loc_id}")
            assert del_resp.status_code == 204

            # Subsequent get -> 404
            missing_resp = await client.get(f"/api/v1/locations/{loc_id}")
            assert missing_resp.status_code == 404
            assert missing_resp.json()["error_code"] == "NOT_FOUND"
    finally:
        await _cleanup_org(session_factory, org_name)


def test_cli_serve_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["serve", "--help"])
    assert result.exit_code == 0
    assert "--host" in result.output
    assert "--port" in result.output
    assert "--reload" in result.output
