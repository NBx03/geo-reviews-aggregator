"""Integration tests for search indexes, sync guard, advanced filters, streaming, and auth."""

import csv
import io
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text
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
    get_or_create_organization,
    upsert_location_source,
)
from reviews_agg.schemas.domain import NormalizedReview, OfficialReply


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


async def test_pg_trgm_and_review_indexes_exist(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ext = (
            await session.execute(
                text("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'")
            )
        ).scalar_one_or_none()
        assert ext == "pg_trgm"

        indexes = set(
            (
                await session.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'reviews'")
                )
            )
            .scalars()
            .all()
        )
        assert "ix_reviews_text_trgm" in indexes
        assert "ix_reviews_source_deleted_rating_pub" in indexes
        assert "ix_reviews_deleted_pub" in indexes


async def test_advanced_filters_dsl_and_streaming_export(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Hardening Filters Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        async with session_factory() as session:
            async with session.begin():
                org = await get_or_create_organization(session, org_name)
                loc = await create_location(session, org.id, f"{org_name} — Branch")
                src_google = await upsert_location_source(
                    session,
                    loc.id,
                    ResolvedLocationUrl(
                        provider=ProviderType.GOOGLE,
                        raw_url="https://www.google.com/maps?cid=15860386367886747232",
                        canonical_url="https://www.google.com/maps?cid=15860386367886747232",
                        external_place_id="cid:15860386367886747232",
                    ),
                )

                # 2026-07-04 = Saturday (6), 2026-07-05 = Sunday (7), 2026-07-06 = Monday (1)
                await bulk_upsert_reviews(
                    session,
                    src_google.id,
                    [
                        NormalizedReview(
                            external_review_id="h-sat-slow",
                            rating=2,
                            text="=SUM(1,2) Медленный сервис в субботу",
                            published_at=datetime(2026, 7, 4, 12, 0, tzinfo=UTC),
                            author_name="Саша",
                            official_reply=OfficialReply(
                                text="Извините за задержку",
                                replied_at=datetime(2026, 7, 7, 12, 0, tzinfo=UTC),  # 72h
                            ),
                            raw_payload={
                                "extracted_details": {
                                    "sub_ratings": {"Еда": 4, "Сервис": 2, "Атмосфера": 3}
                                }
                            },
                        ),
                        NormalizedReview(
                            external_review_id="h-sun-fast",
                            rating=5,
                            text="Отлично посидели в воскресенье",
                            published_at=datetime(2026, 7, 5, 14, 0, tzinfo=UTC),
                            author_name="Таня",
                            official_reply=OfficialReply(
                                text="Ждём снова\u2028До встречи!",
                                replied_at=datetime(2026, 7, 5, 20, 0, tzinfo=UTC),  # 6h
                            ),
                            raw_payload={
                                "extracted_details": {
                                    "sub_ratings": {"Еда": 5, "Сервис": 5, "Атмосфера": 5}
                                }
                            },
                        ),
                        NormalizedReview(
                            external_review_id="h-mon-slow",
                            rating=3,
                            text="В понедельник ждали официанта",
                            published_at=datetime(2026, 7, 6, 10, 0, tzinfo=UTC),
                            author_name="Петя",
                            official_reply=OfficialReply(
                                text="Разберёмся",
                                replied_at=datetime(2026, 7, 8, 22, 0, tzinfo=UTC),  # 60h
                            ),
                            raw_payload={
                                "extracted_details": {
                                    "sub_ratings": {"Еда": 4, "Сервис": 3, "Атмосфера": 4}
                                }
                            },
                        ),
                    ],
                )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. min_reply_time_hours=48
            slow_resp = await client.get(
                "/api/v1/reviews",
                params={"org_id": str(org.id), "min_reply_time_hours": 48},
            )
            assert slow_resp.status_code == 200
            assert {i["external_review_id"] for i in slow_resp.json()["items"]} == {
                "h-sat-slow",
                "h-mon-slow",
            }

            # 2. days_of_week=6,7 (weekend)
            wknd_resp = await client.get(
                "/api/v1/reviews",
                params={"org_id": str(org.id), "days_of_week": "6,7"},
            )
            assert wknd_resp.status_code == 200
            assert {i["external_review_id"] for i in wknd_resp.json()["items"]} == {
                "h-sat-slow",
                "h-sun-fast",
            }

            # 3. sub_rating_aspect=Сервис&max_sub_rating=3
            sub_resp = await client.get(
                "/api/v1/reviews",
                params={
                    "org_id": str(org.id),
                    "sub_rating_aspect": "Сервис",
                    "max_sub_rating": 3,
                },
            )
            assert sub_resp.status_code == 200
            assert {i["external_review_id"] for i in sub_resp.json()["items"]} == {
                "h-sat-slow",
                "h-mon-slow",
            }

            # 4. DSL with day_of_week & reply_time_hours
            dsl_resp = await client.post(
                "/api/v1/reviews/search",
                json={
                    "filter": {
                        "operator": "and",
                        "conditions": [
                            {"field": "location_id", "op": "eq", "value": str(loc.id)},
                            {"field": "day_of_week", "op": "in", "value": [6, 7]},
                            {"field": "reply_time_hours", "op": "gte", "value": 48},
                        ],
                    }
                },
            )
            assert dsl_resp.status_code == 200
            assert dsl_resp.json()["total"] == 1
            assert dsl_resp.json()["items"][0]["external_review_id"] == "h-sat-slow"

            # 5. Streaming CSV export (UTF-8 BOM + =SUM escape)
            csv_resp = await client.get(
                "/api/v1/reviews/export",
                params={"org_id": str(org.id), "format": "csv"},
            )
            assert csv_resp.status_code == 200
            assert csv_resp.content.startswith(b"\xef\xbb\xbf")
            csv_rows = list(csv.DictReader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            assert len(csv_rows) == 3
            sat_row = next(r for r in csv_rows if r["external_review_id"] == "h-sat-slow")
            assert sat_row["text"].startswith("'=SUM(1,2)")

            # 6. Streaming JSONL export
            jsonl_resp = await client.get(
                "/api/v1/reviews/export",
                params={"org_id": str(org.id), "format": "jsonl"},
            )
            assert jsonl_resp.status_code == 200
            assert "application/x-ndjson" in jsonl_resp.headers["content-type"]
            lines = [line for line in jsonl_resp.text.splitlines() if line.strip()]
            assert len(lines) == 3
            parsed_lines = [json.loads(line) for line in lines]
            assert {item["external_review_id"] for item in parsed_lines} == {
                "h-sat-slow",
                "h-sun-fast",
                "h-mon-slow",
            }
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_sync_concurrency_guard_returns_409_conflict(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"Test Hardening Guard Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        async with session_factory() as session:
            async with session.begin():
                org = await get_or_create_organization(session, org_name)
                loc_1 = await create_location(session, org.id, f"{org_name} — Loc 1")
                loc_2 = await create_location(session, org.id, f"{org_name} — Loc 2")
                await upsert_location_source(
                    session,
                    loc_1.id,
                    ResolvedLocationUrl(
                        provider=ProviderType.GOOGLE,
                        raw_url="https://www.google.com/maps?cid=15860386367886747232",
                        canonical_url="https://www.google.com/maps?cid=15860386367886747232",
                        external_place_id="cid:15860386367886747232",
                    ),
                )
                await upsert_location_source(
                    session,
                    loc_2.id,
                    ResolvedLocationUrl(
                        provider=ProviderType.GOOGLE,
                        raw_url="https://www.google.com/maps?cid=15860386367886747233",
                        canonical_url="https://www.google.com/maps?cid=15860386367886747233",
                        external_place_id="cid:15860386367886747233",
                    ),
                )

        active_task_id = str(uuid4())
        lease = await app.state.sync_guard.acquire(
            location_ids=[loc_1.id],
            providers=[ProviderType.GOOGLE],
            task_id=active_task_id,
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Same location -> 409 Conflict
                resp_loc = await client.post(
                    f"/api/v1/locations/{loc_1.id}/sync",
                    json={"providers": ["google"], "mode": "delta"},
                )
                assert resp_loc.status_code == 409
                err_loc = resp_loc.json()
                assert err_loc["error_code"] == "SYNC_IN_PROGRESS"
                assert err_loc["active_task_id"] == active_task_id

                # Different location, same Playwright browser profile (google) -> 409 Conflict
                resp_prof = await client.post(
                    f"/api/v1/locations/{loc_2.id}/sync",
                    json={"providers": ["google"], "mode": "delta"},
                )
                assert resp_prof.status_code == 409
                err_prof = resp_prof.json()
                assert err_prof["error_code"] == "SYNC_IN_PROGRESS"
                assert err_prof["active_task_id"] == active_task_id
        finally:
            await app.state.sync_guard.release(lease)
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_optional_api_key_protection(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "API_KEY", "test-secret")
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # /health remains open
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200

        # /api/v1/* without header -> 401
        missing_resp = await client.get("/api/v1/reviews")
        assert missing_resp.status_code == 401
        assert missing_resp.json()["error_code"] == "UNAUTHORIZED"

        # /api/v1/* with wrong header -> 401
        wrong_resp = await client.get(
            "/api/v1/health/doctor",
            headers={"X-API-Key": "wrong-key"},
        )
        assert wrong_resp.status_code == 401
        assert wrong_resp.json()["error_code"] == "UNAUTHORIZED"

        # /api/v1/* with valid header -> 200
        ok_resp = await client.get(
            "/api/v1/reviews",
            params={"limit": 1},
            headers={"X-API-Key": "test-secret"},
        )
        assert ok_resp.status_code == 200
