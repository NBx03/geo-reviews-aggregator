"""Regression tests from the full QA and Red-Team audit."""

import csv
import io
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import openpyxl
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
from reviews_agg.providers.url_resolver import parse_canonical_url
from reviews_agg.providers.yandex import parse_yandex_state_view
from reviews_agg.repositories import (
    bulk_upsert_reviews,
    create_location,
    get_or_create_organization,
    upsert_location_source,
)
from reviews_agg.schemas.domain import AuthorMeta, NormalizedReview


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


async def test_sql_null_not_dsl_join_fanout_and_like_escaping(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"QA Audit Суши Тест {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        async with session_factory() as session:
            async with session.begin():
                org = await get_or_create_organization(session, org_name)
                loc = await create_location(session, org.id, f"{org_name} — Филиал")
                src = await upsert_location_source(
                    session,
                    loc.id,
                    ResolvedLocationUrl(
                        provider=ProviderType.TWOGIS,
                        raw_url="https://2gis.ru/novosibirsk/firm/70000001999222333",
                        canonical_url="https://2gis.ru/novosibirsk/firm/70000001999222333",
                        external_place_id="70000001999222333",
                    ),
                )

                # Create 4 reviews:
                # 1) Edited 3 times (3 review_history entries) with Cyrillic text & literal '%'
                # 2) NULL text & NULL author & NULL subprovider
                # 3) Text containing literal '_' and 'рыба'
                # 4) Normal text without wildcards
                await bulk_upsert_reviews(
                    session,
                    src.id,
                    [
                        NormalizedReview(
                            external_review_id="qa-fanout",
                            rating=1,
                            text="Первая версия",
                            published_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
                            author_name="Иван",
                            author_meta=AuthorMeta(source_platform="2gis"),
                        ),
                        NormalizedReview(
                            external_review_id="qa-null",
                            rating=4,
                            text=None,
                            published_at=datetime(2026, 6, 2, 10, 0, tzinfo=UTC),
                            author_name=None,
                            author_meta=AuthorMeta(source_platform=None),
                        ),
                        NormalizedReview(
                            external_review_id="qa-wildcards",
                            rating=3,
                            text="Доставка_быстрая, свежая рыба 100%",
                            published_at=datetime(2026, 6, 3, 10, 0, tzinfo=UTC),
                            author_name="Мария",
                            author_meta=AuthorMeta(source_platform="flamp"),
                        ),
                        NormalizedReview(
                            external_review_id="qa-plain",
                            rating=5,
                            text="Отличный сервис",
                            published_at=datetime(2026, 6, 4, 10, 0, tzinfo=UTC),
                            author_name="Олег",
                            author_meta=AuthorMeta(source_platform="2gis"),
                        ),
                    ],
                )
                for step_rating, step_text in (
                    (2, "Вторая версия"),
                    (3, "Третья версия 50%"),
                    (5, "Финальная доставка 100%"),
                ):
                    await bulk_upsert_reviews(
                        session,
                        src.id,
                        [
                            NormalizedReview(
                                external_review_id="qa-fanout",
                                rating=step_rating,
                                text=step_text,
                                published_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
                                author_name="Иван",
                                author_meta=AuthorMeta(source_platform="2gis"),
                            )
                        ],
                    )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Cyrillic case-insensitivity
            r_low = (
                await client.get("/api/v1/reviews", params={"org_id": str(org.id), "q": "доставка"})
            ).json()
            r_up = (
                await client.get("/api/v1/reviews", params={"org_id": str(org.id), "q": "ДОСТАВКА"})
            ).json()
            assert r_low["total"] == r_up["total"] == 2

            # JOIN fan-out protection: 3 history rows must NOT duplicate the review
            ed = (
                await client.get(
                    "/api/v1/reviews",
                    params={"org_id": str(org.id), "was_edited": "true"},
                )
            ).json()
            assert ed["total"] == 1
            assert ed["aggregations"]["by_provider"] == {"2gis": 1}

            pivot = (
                await client.post(
                    "/api/v1/analytics/pivot",
                    json={
                        "filter": {
                            "operator": "and",
                            "conditions": [
                                {"field": "location_id", "op": "eq", "value": str(loc.id)}
                            ],
                        },
                        "group_by": ["provider"],
                    },
                )
            ).json()
            assert pivot["total_matching_reviews"] == 4

            bm = (
                await client.get("/api/v1/analytics/benchmark", params={"org_id": str(org.id)})
            ).json()
            assert bm["rows"][0]["reviews_count"] == 4

            rc = (
                await client.get("/api/v1/analytics/rating-changes", params={"org_id": str(org.id)})
            ).json()
            assert rc["summary"]["upgrades_count"] == 3

            # NULL preservation under NOT (...) and not_contains / exclude_q
            excl = (
                await client.get(
                    "/api/v1/reviews",
                    params={"org_id": str(org.id), "exclude_q": "рыба"},
                )
            ).json()
            assert excl["total"] == 3

            for field, op, value, expected_total in [
                ("text", "not_contains", "рыба", 3),
                ("text", "eq", "несуществующий", 4),
                ("text", "in", ["несуществующий"], 4),
                ("author_name", "eq", "несуществующий", 4),
                ("author_name", "in", ["несуществующий"], 4),
                ("source_subprovider", "eq", "avito", 4),
                ("source_subprovider", "in", ["avito"], 4),
            ]:
                if op == "not_contains":
                    body = {
                        "filter": {
                            "operator": "and",
                            "conditions": [
                                {"field": "location_id", "op": "eq", "value": str(loc.id)},
                                {"field": field, "op": op, "value": value},
                            ],
                        }
                    }
                else:
                    body = {
                        "filter": {
                            "operator": "and",
                            "conditions": [
                                {"field": "location_id", "op": "eq", "value": str(loc.id)}
                            ],
                            "groups": [
                                {
                                    "operator": "not",
                                    "conditions": [{"field": field, "op": op, "value": value}],
                                }
                            ],
                        }
                    }
                resp = await client.post("/api/v1/reviews/search", json=body)
                assert resp.status_code == 200, resp.text
                assert resp.json()["total"] == expected_total, f"Failed for {field} {op}"

            # Literal LIKE wildcard escaping
            q_pct = (
                await client.get("/api/v1/reviews", params={"org_id": str(org.id), "q": "%"})
            ).json()
            q_und = (
                await client.get("/api/v1/reviews", params={"org_id": str(org.id), "q": "_"})
            ).json()
            assert q_pct["total"] == 2
            assert q_und["total"] == 1
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_fuzz_guards_no_500_on_overflow_nul_subrating_and_dates(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = f"QA Fuzz Org {uuid4()}"
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        async with session_factory() as session:
            async with session.begin():
                org = await get_or_create_organization(session, org_name)
                loc = await create_location(session, org.id, f"{org_name} — Branch")
                src = await upsert_location_source(
                    session,
                    loc.id,
                    ResolvedLocationUrl(
                        provider=ProviderType.GOOGLE,
                        raw_url="https://www.google.com/maps?cid=15860386367886747232",
                        canonical_url="https://www.google.com/maps?cid=15860386367886747232",
                        external_place_id="cid:15860386367886747232",
                    ),
                )
                await bulk_upsert_reviews(
                    session,
                    src.id,
                    [
                        NormalizedReview(
                            external_review_id="sub-str",
                            rating=4,
                            text="Non-numeric subrating",
                            published_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
                            raw_payload={
                                "extracted_details": {"sub_ratings": {"Сервис": "не указано"}}
                            },
                        ),
                        NormalizedReview(
                            external_review_id="sub-huge",
                            rating=4,
                            text="Overflow subrating",
                            published_at=datetime(2026, 6, 2, 10, 0, tzinfo=UTC),
                            raw_payload={
                                "extracted_details": {"sub_ratings": {"Сервис": "9" * 400}}
                            },
                        ),
                        NormalizedReview(
                            external_review_id="sub-valid",
                            rating=5,
                            text="Valid subrating",
                            published_at=datetime(2026, 6, 3, 10, 0, tzinfo=UTC),
                            raw_payload={"extracted_details": {"sub_ratings": {"Сервис": "5"}}},
                        ),
                    ],
                )

        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            # Safe CASE cast for sub_rating_aspect
            sub_resp = await client.get(
                "/api/v1/reviews",
                params={"org_id": str(org.id), "sub_rating_aspect": "Сервис", "min_sub_rating": 4},
            )
            assert sub_resp.status_code == 200
            assert sub_resp.json()["total"] == 1
            assert sub_resp.json()["items"][0]["external_review_id"] == "sub-valid"

            # Overflow int64/int32 -> 422 (never 500)
            for method, path, kw in [
                ("GET", "/api/v1/reviews", {"params": {"offset": 99999999999999999999}}),
                ("GET", "/api/v1/reviews", {"params": {"min_text_length": 99999999999999999999}}),
                ("GET", "/api/v1/reviews/export", {"params": {"offset": 99999999999999999999}}),
                (
                    "GET",
                    "/api/v1/analytics/attention",
                    {"params": {"offset": 99999999999999999999}},
                ),
                ("GET", "/api/v1/sync-runs", {"params": {"offset": 99999999999999999999}}),
                (
                    "POST",
                    "/api/v1/reviews/search",
                    {
                        "json": {
                            "filter": {
                                "operator": "and",
                                "conditions": [
                                    {
                                        "field": "text_length",
                                        "op": "gte",
                                        "value": 99999999999999999999,
                                    }
                                ],
                            }
                        }
                    },
                ),
            ]:
                resp = await client.request(method, path, **kw)
                assert resp.status_code == 422, f"{method} {path} returned {resp.status_code}"

            # NUL bytes -> 422 (never 500)
            for method, path, kw in [
                ("GET", "/api/v1/reviews", {"params": {"q": "bad\x00str"}}),
                ("GET", "/api/v1/analytics/keywords", {"params": {"keywords": "bad\x00kw"}}),
                ("GET", "/api/v1/organizations/bad%00org/summary", {}),
                (
                    "POST",
                    "/api/v1/reviews/search",
                    {
                        "json": {
                            "filter": {
                                "operator": "and",
                                "conditions": [
                                    {"field": "text", "op": "contains", "value": "a\x00b"}
                                ],
                            }
                        }
                    },
                ),
            ]:
                resp = await client.request(method, path, **kw)
                assert resp.status_code == 422, f"NUL {method} {path} returned {resp.status_code}"

            # VARCHAR(255) overflow -> 422 (never 500)
            long_resp = await client.post(
                "/api/v1/locations",
                json={
                    "org_name": "X" * 300,
                    "name": "Y" * 300,
                    "urls": ["https://2gis.ru/novosibirsk/firm/70000001097251498"],
                },
            )
            assert long_resp.status_code == 422

            # Inverted date range -> 422
            inv_rev = await client.get(
                "/api/v1/reviews",
                params={"date_from": "2026-12-31", "date_to": "2026-01-01"},
            )
            assert inv_rev.status_code == 422
            inv_ana = await client.get(
                "/api/v1/analytics/trends",
                params={"date_from": "2026-12-31", "date_to": "2026-01-01"},
            )
            assert inv_ana.status_code == 422

            # Empty 0-row export across all 4 formats
            for fmt in ("csv", "xlsx", "json", "jsonl"):
                exp = await client.get(
                    "/api/v1/reviews/export",
                    params={"org_id": str(org.id), "format": fmt, "q": "неттакогослова99999"},
                )
                assert exp.status_code == 200
                if fmt == "csv":
                    rows = list(csv.reader(io.StringIO(exp.content.decode("utf-8-sig"))))
                    assert len(rows) == 1
                elif fmt == "xlsx":
                    wb = openpyxl.load_workbook(io.BytesIO(exp.content), read_only=True)
                    rows = list(wb.active.iter_rows(values_only=True))
                    assert len(rows) == 1
                    wb.close()
                elif fmt == "json":
                    assert json.loads(exp.content.decode("utf-8")) == []
                else:
                    assert exp.content == b""

            # All OpenAPI examples return 200 OK
            openapi = (await client.get("/openapi.json")).json()
            for path, methods in openapi.get("paths", {}).items():
                for method, op in methods.items():
                    req_body = op.get("requestBody", {})
                    content = req_body.get("content", {}).get("application/json", {})
                    for ex_obj in content.get("examples", {}).values():
                        ex_resp = await client.request(method.upper(), path, json=ex_obj["value"])
                        assert ex_resp.status_code == 200, ex_resp.text
    finally:
        await _cleanup_org(session_factory, org_name)


def test_url_resolver_rejects_excessive_place_id_and_yandex_zero_rating_is_none() -> None:
    from reviews_agg.providers.base import InvalidUrlError

    with pytest.raises(InvalidUrlError):
        parse_canonical_url(f"https://2gis.ru/novosibirsk/firm/{'9' * 260}")

    html = (
        '<script class="state-view">'
        '{"config":{"csrfToken":"tok"},"stack":[{"results":{"items":[{'
        '"id":"225003793001","ratingData":{"ratingValue":0,"ratingCount":0,"reviewCount":0},'
        '"coordinates":[82.931193,55.031735],"categories":[{"name":"Пункт выдачи"}]'
        "}]}}]}</script>"
    )
    summary = parse_yandex_state_view(html)
    assert summary.rating is None
    assert summary.ratings_count == 0
    assert summary.reviews_count == 0
