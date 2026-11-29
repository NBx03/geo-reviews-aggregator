"""Offline unit tests for TwoGisProvider using saved fixtures and httpx.MockTransport."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from reviews_agg.db.models import ProviderType
from reviews_agg.providers import (
    ProviderParseError,
    ProviderTimeoutError,
    RateLimitError,
    TwoGisProvider,
)
from reviews_agg.providers.twogis import (
    _extract_average_check,
    _parse_catalog_item,
    _parse_emojis,
    _parse_facts,
    _parse_rating_breakdown,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SAMPLE_CANONICAL_URL = (
    "https://2gis.ru/novosibirsk/firm/70000001097251498/"
    "82.942606%2C55.010652/tab/reviews?m=82.941935%2C55.010307%2F17.08"
)
SAMPLE_BRANCH_ID = "70000001097251498"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _make_raw_review(
    review_id: str,
    *,
    rating: int = 5,
    text: str | None = "Отлично",
    date_created: str = "2026-01-10T12:00:00+07:00",
    date_edited: str | None = None,
    provider: str = "2gis",
    photos: list[dict[str, Any]] | None = None,
    official_answer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": review_id,
        "rating": rating,
        "text": text,
        "date_created": date_created,
        "date_edited": date_edited,
        "provider": provider,
        "likes_count": 2,
        "comments_count": 1,
        "is_hidden": False,
        "hiding_reason": None,
        "is_rated": True,
        "trust_factors": [{"code": "verified_visit", "title": "Подтверждённый визит"}],
        "user": {
            "name": "Тестовый Пользователь",
            "reviews_count": 7,
            "photo_preview_urls": {
                "64x64": "https://cdn.2gis.com/avatar_64.jpg",
                "320x": "https://cdn.2gis.com/avatar_320.jpg",
                "url": "",
            },
        },
        "photos": photos or [],
        "official_answer": official_answer,
    }


class TestTwoGisProviderFixturesAndMapping:
    """Tests using real saved 2GIS API responses and edge-case payloads."""

    async def test_fetch_real_fixtures_skips_catalog_without_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from reviews_agg.config import settings

        monkeypatch.setattr(settings, "TWOGIS_CATALOG_API_KEY", None)
        reviews_payload = _load_fixture("twogis_reviews_sample.json")
        ratings_payload = _load_fixture("twogis_ratings_sample.json")
        catalog_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal catalog_called
            assert "Authorization" not in request.headers
            url = str(request.url)
            if "/3.0/branches/" in url and "/reviews" in url:
                return httpx.Response(200, json=reviews_payload)
            if "/2.0/objects/" in url and "/ratings" in url:
                return httpx.Response(200, json=ratings_payload)
            if "catalog.api.2gis.com" in url:
                catalog_called = True
                return httpx.Response(
                    200,
                    json={"meta": {"code": 403, "error": {"type": "forbidden"}}},
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            result = await provider.fetch(SAMPLE_BRANCH_ID, SAMPLE_CANONICAL_URL)

        assert not catalog_called
        assert result.summary.provider == ProviderType.TWOGIS
        assert result.summary.external_place_id == SAMPLE_BRANCH_ID
        assert result.summary.rating == Decimal("4.7")
        assert result.summary.ratings_count == 29
        assert result.summary.reviews_count == 12
        assert result.summary.latitude == pytest.approx(55.010652)
        assert result.summary.longitude == pytest.approx(82.942606)
        assert result.summary.parsed_address is None
        assert len(result.reviews) == 12

        edited_with_reply = next(r for r in result.reviews if r.external_review_id == "202290065")
        assert edited_with_reply.rating == 5
        assert edited_with_reply.published_at == datetime(
            2025, 11, 26, 10, 11, 37, 186825, tzinfo=UTC
        )
        assert edited_with_reply.edited_at == datetime(2025, 11, 27, 0, 11, 29, 901504, tzinfo=UTC)
        assert edited_with_reply.official_reply is not None
        assert edited_with_reply.official_reply.author_name == "All week, столовая"

    async def test_fetch_calls_catalog_when_catalog_key_configured(self) -> None:
        reviews_payload = _load_fixture("twogis_reviews_sample.json")
        ratings_payload = _load_fixture("twogis_ratings_sample.json")
        catalog_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal catalog_called
            url = str(request.url)
            if "/3.0/branches/" in url and "/reviews" in url:
                return httpx.Response(200, json=reviews_payload)
            if "/2.0/objects/" in url and "/ratings" in url:
                return httpx.Response(200, json=ratings_payload)
            if "catalog.api.2gis.com" in url:
                catalog_called = True
                assert request.url.params.get("key") == "cat-key"
                return httpx.Response(
                    200,
                    json={"meta": {"code": 403, "error": {"type": "forbidden"}}},
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                catalog_api_key="cat-key",
                client=client,
                page_delay_sec=0.0,
            )
            result = await provider.fetch(SAMPLE_BRANCH_ID, SAMPLE_CANONICAL_URL)

        assert catalog_called
        assert result.summary.latitude == pytest.approx(55.010652)
        assert result.summary.longitude == pytest.approx(82.942606)

    async def test_maps_photos_reply_flamp_no_text_and_edited_at_variants(self) -> None:
        reviews_payload = {
            "meta": {
                "branch_rating": 4.5,
                "branch_reviews_count": 4,
                "total_count": 4,
            },
            "reviews": [
                _make_raw_review(
                    "rev_photos_reply",
                    text="  Вкусный кофе!  ",
                    date_created="2026-02-01T10:00:00+00:00",
                    date_edited="2026-02-02T12:00:00+00:00",
                    photos=[
                        {
                            "url": "https://cdn.2gis.com/photo_full.jpg",
                            "preview_urls": {
                                "320x": "https://cdn.2gis.com/photo_320.jpg",
                                "640x": "https://cdn.2gis.com/photo_640.jpg",
                            },
                        }
                    ],
                    official_answer={
                        "text": "  Спасибо за отзыв! ",
                        "date_created": "2026-02-03T09:00:00+00:00",
                        "org_name": "Кофейня",
                    },
                ),
                _make_raw_review(
                    "rev_flamp",
                    provider="flamp",
                    text="Пришёл с флампа",
                    date_created="2026-01-20T10:00:00+00:00",
                    date_edited="2026-01-20T10:00:00+00:00",
                ),
                _make_raw_review(
                    "rev_no_text",
                    text="   ",
                    date_created="2026-01-15T10:00:00+00:00",
                ),
                {
                    **_make_raw_review(
                        "rev_media_field",
                        text="Фото через media",
                        date_created="2026-01-14T10:00:00+00:00",
                    ),
                    "photos": None,
                    "media": [
                        {
                            "preview_urls": {
                                "320x": "https://cdn.2gis.com/media_320.jpg",
                                "1920x": "https://cdn.2gis.com/media_1920.jpg",
                            }
                        }
                    ],
                },
            ],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/reviews" in url:
                return httpx.Response(200, json=reviews_payload)
            if "/ratings" in url:
                return httpx.Response(200, json={"ratings": {"5": 4}})
            return httpx.Response(403)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            result = await provider.fetch("123", "https://2gis.ru/firm/123")

        r1, r2, r3, r4 = result.reviews
        assert r1.text == "Вкусный кофе!"
        assert r1.edited_at == datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
        assert r1.author_avatar_url == "https://cdn.2gis.com/avatar_320.jpg"
        assert r1.author_meta.reviews_count == 7
        assert r1.author_meta.badges == ["Подтверждённый визит"]
        assert r1.author_meta.extra["likes_count"] == 2
        assert len(r1.photos) == 1
        assert r1.photos[0].url == "https://cdn.2gis.com/photo_full.jpg"
        assert r1.photos[0].preview_url == "https://cdn.2gis.com/photo_320.jpg"
        assert r1.official_reply is not None
        assert r1.official_reply.text == "Спасибо за отзыв!"
        assert r1.official_reply.author_name == "Кофейня"

        assert r2.author_meta.source_platform == "flamp"
        assert r2.edited_at is None  # identical to published_at

        assert r3.text is None

        assert len(r4.photos) == 1
        assert r4.photos[0].url == "https://cdn.2gis.com/media_1920.jpg"
        assert r4.photos[0].preview_url == "https://cdn.2gis.com/media_320.jpg"


class TestTwoGisPaginationDeltaAndLimits:
    """Tests for multi-page pagination, deduplication, delta stop, and max_reviews."""

    async def test_multipage_pagination_and_deduplication(self) -> None:
        page1_reviews = [
            _make_raw_review(f"id_{i}", date_created=f"2026-02-{28 - i:02d}T10:00:00+00:00")
            for i in range(1, 51)
        ]
        # Page 2 repeats id_50 due to pagination shift and adds id_51, id_52
        page2_reviews = [
            _make_raw_review("id_50", date_created="2026-01-01T10:00:00+00:00"),
            _make_raw_review("id_51", date_created="2025-12-30T10:00:00+00:00"),
            _make_raw_review("id_52", date_created="2025-12-29T10:00:00+00:00"),
        ]
        # Note: use valid ISO dates on page 1
        for idx, item in enumerate(page1_reviews):
            day = 28 - (idx % 28)
            month = 2 if idx < 28 else 1
            item["date_created"] = f"2026-{month:02d}-{day:02d}T10:00:00+00:00"

        review_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal review_calls
            url = str(request.url)
            if "/reviews" in url:
                review_calls += 1
                offset = int(request.url.params.get("offset", "0"))
                if offset == 0:
                    return httpx.Response(
                        200,
                        json={
                            "meta": {
                                "branch_rating": 4.8,
                                "branch_reviews_count": 52,
                                "total_count": 52,
                            },
                            "reviews": page1_reviews,
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "branch_rating": 4.8,
                            "branch_reviews_count": 52,
                            "total_count": 52,
                        },
                        "reviews": page2_reviews,
                    },
                )
            if "/ratings" in url:
                return httpx.Response(200, json={"ratings": {"5": 60}})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            result = await provider.fetch("123", "https://2gis.ru/firm/123")

        assert review_calls == 2
        assert len(result.reviews) == 52
        assert len({r.external_review_id for r in result.reviews}) == 52

    async def test_delta_mode_stops_without_requesting_next_page(self) -> None:
        since_dt = datetime(2026, 2, 10, 0, 0, tzinfo=UTC)
        page1 = [
            _make_raw_review("new_1", date_created="2026-02-15T10:00:00+00:00"),
            _make_raw_review(
                "edited_new",
                date_created="2025-12-01T10:00:00+00:00",
                date_edited="2026-02-12T10:00:00+00:00",
            ),
            _make_raw_review("old_1", date_created="2026-02-01T10:00:00+00:00"),
        ]
        review_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal review_calls
            url = str(request.url)
            if "/reviews" in url:
                review_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "branch_rating": 4.6,
                            "branch_reviews_count": 100,
                            "total_count": 100,
                            "next_link": "https://public-api.reviews.2gis.com/3.0/branches/123/reviews?offset=50",
                        },
                        "reviews": page1,
                    },
                )
            if "/ratings" in url:
                return httpx.Response(200, json={"ratings": {"5": 100}})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            result = await provider.fetch(
                "123",
                "https://2gis.ru/firm/123",
                since_dt=since_dt,
            )

        assert review_calls == 1
        assert [r.external_review_id for r in result.reviews] == ["new_1", "edited_new"]

    async def test_max_reviews_truncates_and_stops_pagination(self) -> None:
        page1 = [
            _make_raw_review(f"rev_{i}", date_created=f"2026-02-{20 - i:02d}T10:00:00+00:00")
            for i in range(1, 6)
        ]
        review_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal review_calls
            url = str(request.url)
            if "/reviews" in url:
                review_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "branch_rating": 5.0,
                            "branch_reviews_count": 20,
                            "total_count": 20,
                            "next_link": "https://public-api.reviews.2gis.com/3.0/branches/123/reviews?offset=50",
                        },
                        "reviews": page1,
                    },
                )
            if "/ratings" in url:
                return httpx.Response(200, json={"ratings": {"5": 20}})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            result = await provider.fetch("123", "https://2gis.ru/firm/123", max_reviews=3)

        assert review_calls == 1
        assert [r.external_review_id for r in result.reviews] == ["rev_1", "rev_2", "rev_3"]


class TestTwoGisErrorHandling:
    """Tests for HTTP 429, timeouts, and malformed JSON responses."""

    async def test_429_raises_rate_limit_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            with pytest.raises(RateLimitError) as exc_info:
                await provider.fetch("123", "https://2gis.ru/firm/123")

        assert exc_info.value.code == "RATE_LIMIT"

    async def test_timeout_raises_provider_timeout_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("Timed out", request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            with pytest.raises(ProviderTimeoutError) as exc_info:
                await provider.fetch("123", "https://2gis.ru/firm/123")

        assert exc_info.value.code == "TIMEOUT"

    async def test_invalid_json_raises_provider_parse_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>not json</html>", request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(client=client, page_delay_sec=0.0)
            with pytest.raises(ProviderParseError) as exc_info:
                await provider.fetch("123", "https://2gis.ru/firm/123")

        assert exc_info.value.code == "PARSE_ERROR"


class TestTwoGisExtendedMetadataAndBranches:
    """Offline tests for rating_breakdown, facts, emojis, catalog metadata, and branches."""

    def test_pure_parsers_on_fixtures(self) -> None:
        ratings_payload = _load_fixture("twogis_ratings_sample.json")
        breakdown, total = _parse_rating_breakdown(ratings_payload)
        assert breakdown == {"1": 1, "2": 0, "3": 1, "4": 4, "5": 23}
        assert total == 29

        facts_payload = _load_fixture("twogis_facts_sample.json")
        facts = _parse_facts(facts_payload)
        assert len(facts) == 9
        assert facts[0].name == "роллы"

        emojis_payload = _load_fixture("twogis_emojis_sample.json")
        emoji_counts = _parse_emojis(reviews_raw=emojis_payload["reviews"])
        assert emoji_counts == {"green_heart": 1, "fire": 3}

        catalog_payload = _load_fixture("twogis_catalog_byid_sample.json")
        item = catalog_payload["result"]["items"][0]
        address, lat, lon, meta = _parse_catalog_item(item)
        assert address == "Новосибирск, улица Никитина, 62"
        assert lat == pytest.approx(55.012088)
        assert lon == pytest.approx(82.96052)
        assert meta.external_org_id == "70000001034693054"
        assert meta.org_name == "Суши Восток"
        assert meta.branch_count == 3
        assert meta.average_check_rub == 850
        assert meta.average_check_text == "Средний чек 850 ₽"
        assert meta.rubrics == ["Доставка еды", "Суши-бары"]
        assert meta.schedule_summary == "Ежедневно 10:00–23:00"
        assert meta.attributes == ["Доставка", "Оплата картой", "Wi-Fi"]

        assert _extract_average_check("Средний чек 500–1000 ₽") == (750, "Средний чек 500–1000 ₽")

    async def test_fetch_collects_full_metadata_and_tolerates_auxiliary_failures(self) -> None:
        reviews_payload = _load_fixture("twogis_reviews_sample.json")
        ratings_payload = _load_fixture("twogis_ratings_sample.json")
        summary_payload = _load_fixture("twogis_summary_sample.json")
        facts_payload = _load_fixture("twogis_facts_sample.json")
        catalog_payload = _load_fixture("twogis_catalog_byid_sample.json")

        # Inject emojis into the first review to test live aggregation inside fetch()
        reviews_payload["reviews"][0]["emojis"] = [
            {"id": "green_heart", "count": 2},
            {"id": "fire", "count": 1},
        ]

        def ok_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/3.0/branches/" in url and "/reviews" in url:
                return httpx.Response(200, json=reviews_payload)
            if "/2.0/objects/" in url and "/ratings" in url:
                return httpx.Response(200, json=ratings_payload)
            if "/2.0/objects/" in url and "/summary" in url:
                return httpx.Response(200, json=summary_payload)
            if "/2.0/objects/branch/" in url and "/facts" in url:
                return httpx.Response(200, json=facts_payload)
            if "catalog.api.2gis.com/3.0/items/byid" in url:
                return httpx.Response(200, json=catalog_payload)
            return httpx.Response(404)

        transport = httpx.MockTransport(ok_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                catalog_api_key="cat-key",
                client=client,
                page_delay_sec=0.0,
            )
            result = await provider.fetch(SAMPLE_BRANCH_ID, SAMPLE_CANONICAL_URL)

        s = result.summary
        assert s.rating_breakdown == {"1": 1, "2": 0, "3": 1, "4": 4, "5": 23}
        assert s.parsed_address == "Новосибирск, улица Никитина, 62"
        assert s.metadata.average_check_rub == 850
        assert s.metadata.external_org_id == "70000001034693054"
        assert s.metadata.branch_count == 3
        assert s.metadata.ai_summary is not None and "доставки суши" in s.metadata.ai_summary
        assert len(s.metadata.facts) == 9
        assert s.metadata.emojis == {"green_heart": 3, "fire": 1}

        # Now verify best-effort resilience when facts/summary/catalog fail with 500/403
        def partial_fail_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/3.0/branches/" in url and "/reviews" in url:
                return httpx.Response(200, json=reviews_payload)
            if "/2.0/objects/" in url and "/ratings" in url:
                return httpx.Response(200, json=ratings_payload)
            if "/facts" in url:
                return httpx.Response(500)
            if "/summary" in url:
                return httpx.Response(500)
            if "catalog.api.2gis.com" in url:
                return httpx.Response(403)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(partial_fail_handler)) as client:
            provider = TwoGisProvider(
                catalog_api_key="cat-key",
                client=client,
                page_delay_sec=0.0,
            )
            resilient = await provider.fetch(SAMPLE_BRANCH_ID, SAMPLE_CANONICAL_URL)

        assert len(resilient.reviews) == 12
        assert resilient.summary.rating == Decimal("4.7")
        assert resilient.summary.metadata.facts == []
        assert resilient.summary.metadata.ai_summary is None
        assert resilient.summary.latitude == pytest.approx(55.010652)

    async def test_discover_branches_returns_all_org_branches(self) -> None:
        byid_payload = _load_fixture("twogis_catalog_byid_sample.json")
        branches_payload = _load_fixture("twogis_catalog_branches_sample.json")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "items/byid" in url:
                return httpx.Response(200, json=byid_payload)
            if "3.0/items" in url and "org_id=70000001034693054" in url:
                return httpx.Response(200, json=branches_payload)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = TwoGisProvider(catalog_api_key="cat-key", client=client)
            candidates = await provider.discover_branches("70000001034693055")

        assert len(candidates) == 3
        assert [c.external_place_id for c in candidates] == [
            "70000001034693055",
            "70000001055555501",
            "70000001055555502",
        ]
        assert candidates[1].external_org_id == "70000001034693054"
        assert (
            candidates[1].canonical_url == "https://2gis.ru/firm/70000001055555501/82.9122,55.0521"
        )
        assert candidates[1].rating == Decimal("4.7")
        assert candidates[1].reviews_count == 512


class TestTwoGisRetriesAndStreaming:
    @staticmethod
    def _raw_review(review_id: str, rating: int, text: str, date_created: str) -> dict[str, object]:
        return {
            "id": review_id,
            "rating": rating,
            "text": text,
            "date_created": date_created,
            "date_edited": None,
            "user": {"name": "Тест"},
            "official_answer": None,
            "photos": [],
            "media": [],
        }

    async def test_retry_on_transient_429_then_success(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if "/2.0/objects/" in request.url.path:
                return httpx.Response(
                    200, json={"rating": 4.8, "ratings_count": 5, "reviews_count": 1}
                )
            if "/3.0/branches/" in request.url.path and request.url.path.endswith("/reviews"):
                calls += 1
                if calls == 1:
                    return httpx.Response(429, json={"meta": {"code": 429}})
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "code": 200,
                            "branch_rating": 4.8,
                            "branch_reviews_count": 1,
                            "total_count": 1,
                        },
                        "reviews": [
                            self._raw_review("r1", 5, "Отлично", "2026-03-01T12:00:00+03:00")
                        ],
                    },
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                client=client,
                page_delay_sec=0.0,
                max_retries=3,
                retry_wait_sec=0.0,
            )
            result = await provider.fetch("123", "https://2gis.ru/firm/123")

        assert calls == 2
        assert [r.external_review_id for r in result.reviews] == ["r1"]
        assert result.summary is not None
        assert result.summary.rating == Decimal("4.8")

    async def test_retry_on_transient_503_then_success(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if "/2.0/objects/" in request.url.path:
                return httpx.Response(
                    200, json={"rating": 4.5, "ratings_count": 3, "reviews_count": 1}
                )
            if "/3.0/branches/" in request.url.path and request.url.path.endswith("/reviews"):
                calls += 1
                if calls == 1:
                    return httpx.Response(503, json={"error": "unavailable"})
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "code": 200,
                            "branch_rating": 4.5,
                            "branch_reviews_count": 1,
                            "total_count": 1,
                        },
                        "reviews": [
                            self._raw_review("r2", 4, "Хорошо", "2026-03-01T12:00:00+03:00")
                        ],
                    },
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                client=client,
                page_delay_sec=0.0,
                max_retries=3,
                retry_wait_sec=0.0,
            )
            result = await provider.fetch("123", "https://2gis.ru/firm/123")

        assert calls == 2
        assert [r.external_review_id for r in result.reviews] == ["r2"]

    async def test_rate_limit_exhausted_raises_after_retries(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if "/2.0/objects/" in request.url.path:
                return httpx.Response(404)
            if "/3.0/branches/" in request.url.path and request.url.path.endswith("/reviews"):
                calls += 1
                return httpx.Response(429, json={"meta": {"code": 429}})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                client=client,
                page_delay_sec=0.0,
                max_retries=3,
                retry_wait_sec=0.0,
            )
            with pytest.raises(RateLimitError):
                await provider.fetch("123", "https://2gis.ru/firm/123")

        assert calls == 3

    async def test_iter_pages_resumes_from_start_offset(self) -> None:
        seen_offsets: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if "/2.0/objects/" in request.url.path:
                return httpx.Response(
                    200, json={"rating": 4.9, "ratings_count": 100, "reviews_count": 51}
                )
            if "/3.0/branches/" in request.url.path and request.url.path.endswith("/reviews"):
                offset_param = request.url.params.get("offset")
                seen_offsets.append(offset_param)
                assert offset_param == "50"
                return httpx.Response(
                    200,
                    json={
                        "meta": {
                            "code": 200,
                            "branch_rating": 4.9,
                            "branch_reviews_count": 51,
                            "total_count": 51,
                            "next_link": None,
                        },
                        "reviews": [
                            self._raw_review("r51", 5, "Последний", "2026-02-20T10:00:00+03:00")
                        ],
                    },
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TwoGisProvider(
                client=client,
                page_delay_sec=0.0,
                max_retries=3,
                retry_wait_sec=0.0,
            )
            pages = [
                page
                async for page in provider.iter_pages(
                    "123",
                    "https://2gis.ru/firm/123",
                    start_offset=50,
                )
            ]

        assert seen_offsets == ["50"]
        assert len(pages) == 1
        page = pages[0]
        assert page.offset == 50
        assert page.next_offset == 51
        assert page.has_more is False
        assert page.summary is not None
        assert page.summary.rating == Decimal("4.9")
        assert [r.external_review_id for r in page.reviews] == ["r51"]
