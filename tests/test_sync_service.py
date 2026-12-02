"""Integration tests for SyncService and repositories against live PostgreSQL."""

import json
import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from reviews_agg.config import settings
from reviews_agg.db.models import Organization, ProviderType, SyncMode, SyncStatus
from reviews_agg.providers import TwoGisProvider
from reviews_agg.providers.base import BaseReviewProvider, CaptchaRequiredError
from reviews_agg.repositories import get_location_with_sources, list_reviews, list_sync_runs
from reviews_agg.schemas.domain import (
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewFact,
    SourceMetadata,
)
from reviews_agg.services import SyncService


class _FakeProvider(BaseReviewProvider):
    """In-memory programmable review provider for integration testing."""

    def __init__(
        self,
        provider_type: ProviderType,
        result_factory: Callable[..., ProviderFetchResult] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.provider = provider_type
        self._result_factory = result_factory
        self._error = error
        self.received_since_dts: list[datetime | None] = []

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        self.received_since_dts.append(since_dt)
        if self._error is not None:
            raise self._error
        assert self._result_factory is not None
        return self._result_factory(external_place_id, canonical_url, since_dt, max_reviews)


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create a per-test asyncpg session factory bound to the active event loop."""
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


class TestSyncServiceIntegration:
    """Integration tests executing full repository and service transactions in PostgreSQL."""

    async def test_sync_idempotency_and_delta_reply_update(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_name = f"Test Org Idempotency {uuid4()}"
        base_dt = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)

        reviews_state = [
            NormalizedReview(
                external_review_id="rev-1",
                rating=5,
                text="Прекрасный кофе",
                published_at=base_dt,
                author_name="Анна",
            ),
            NormalizedReview(
                external_review_id="rev-2",
                rating=4,
                text="Уютно",
                published_at=base_dt - timedelta(days=1),
                author_name="Иван",
            ),
            NormalizedReview(
                external_review_id="rev-3",
                rating=5,
                text="Быстрое обслуживание",
                published_at=base_dt - timedelta(days=2),
                author_name="Мария",
            ),
        ]

        def factory_fn(place_id: str, url: str, *_args: object) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.TWOGIS,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("4.7"),
                    ratings_count=30,
                    reviews_count=3,
                    latitude=55.010652,
                    longitude=82.942606,
                ),
                reviews=list(reviews_state),
            )

        fake_2gis = _FakeProvider(ProviderType.TWOGIS, result_factory=factory_fn)
        service = SyncService(
            session_factory,
            providers={ProviderType.TWOGIS: fake_2gis},
            delta_lookback_days=3,
        )

        try:
            location, _ = await service.add_location_with_urls(
                org_name=org_name,
                location_name="Филиал 1",
                urls=["https://2gis.ru/novosibirsk/firm/70000001097251498"],
            )

            report_1 = await service.sync_location(location.id, mode=SyncMode.DELTA)
            assert report_1.overall_status == SyncStatus.SUCCESS
            assert report_1.sources[0].inserted == 3
            assert report_1.sources[0].updated == 0
            assert fake_2gis.received_since_dts[0] is None

            report_2 = await service.sync_location(location.id, mode=SyncMode.DELTA)
            assert report_2.sources[0].inserted == 0
            assert report_2.sources[0].updated == 0
            assert fake_2gis.received_since_dts[1] == base_dt - timedelta(days=3)

            # Add an official reply to rev-2 and resync
            reviews_state[1] = reviews_state[1].model_copy(
                update={
                    "official_reply": OfficialReply(
                        text="Спасибо за визит!",
                        replied_at=base_dt + timedelta(hours=2),
                        author_name="Администратор",
                    )
                }
            )

            report_3 = await service.sync_location(location.id, mode=SyncMode.DELTA)
            assert report_3.sources[0].inserted == 0
            assert report_3.sources[0].updated == 1

            async with session_factory() as session:
                items, total = await list_reviews(session, location.id, has_reply=True)
                assert total == 1
                assert items[0][0].external_review_id == "rev-2"
                assert items[0][0].official_reply is not None
                assert items[0][0].official_reply["text"] == "Спасибо за визит!"
        finally:
            await _cleanup_org(session_factory, org_name)

    async def test_partial_failure_isolation_persists_successful_source_and_error_audit(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_name = f"Test Org Partial {uuid4()}"
        now_dt = datetime(2026, 3, 12, 10, 0, tzinfo=UTC)

        def ok_2gis(place_id: str, url: str, *_args: object) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.TWOGIS,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("4.9"),
                    ratings_count=20,
                    reviews_count=2,
                ),
                reviews=[
                    NormalizedReview(
                        external_review_id="tg-1",
                        rating=5,
                        text="Супер",
                        published_at=now_dt,
                    ),
                    NormalizedReview(
                        external_review_id="tg-2",
                        rating=5,
                        text="Вкусно",
                        published_at=now_dt - timedelta(hours=1),
                    ),
                ],
            )

        fake_2gis = _FakeProvider(ProviderType.TWOGIS, result_factory=ok_2gis)
        fake_yandex = _FakeProvider(
            ProviderType.YANDEX,
            error=CaptchaRequiredError("SmartCaptcha challenge encountered"),
        )
        service = SyncService(
            session_factory,
            providers={
                ProviderType.TWOGIS: fake_2gis,
                ProviderType.YANDEX: fake_yandex,
            },
        )

        try:
            location, _ = await service.add_location_with_urls(
                org_name=org_name,
                location_name="Филиал 2",
                urls=[
                    "https://2gis.ru/novosibirsk/firm/111222333",
                    "https://yandex.ru/maps/org/test_cafe/444555666/",
                ],
            )

            report = await service.sync_location(location.id)
            assert report.overall_status == SyncStatus.PARTIAL

            async with session_factory() as session:
                items, total = await list_reviews(session, location.id)
                assert total == 2
                assert all(prov == ProviderType.TWOGIS for _, prov in items)

                refreshed = await get_location_with_sources(session, location.id)
                assert refreshed is not None
                by_provider = {s.provider: s for s in refreshed.sources}
                assert by_provider[ProviderType.TWOGIS].last_sync_status == SyncStatus.SUCCESS
                assert by_provider[ProviderType.YANDEX].last_sync_status == SyncStatus.FAILED
                assert by_provider[ProviderType.YANDEX].last_error == (
                    "SmartCaptcha challenge encountered"
                )

                runs = await list_sync_runs(session, location.id)
                yandex_runs = [run for run, prov in runs if prov == ProviderType.YANDEX]
                assert len(yandex_runs) == 1
                assert yandex_runs[0].status == SyncStatus.FAILED
                assert yandex_runs[0].error_code == "CAPTCHA_REQUIRED"
        finally:
            await _cleanup_org(session_factory, org_name)

    async def test_weighted_rating_and_geo_mismatch_warnings(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_name = f"Test Org Geo {uuid4()}"

        def src_2gis(place_id: str, url: str, *_args: object) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.TWOGIS,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("5.0"),
                    ratings_count=100,
                    reviews_count=10,
                    latitude=54.845000,
                    longitude=83.098000,
                ),
                reviews=[],
            )

        def src_google(place_id: str, url: str, *_args: object) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.GOOGLE,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("4.0"),
                    ratings_count=300,
                    reviews_count=25,
                    # ~600 m north
                    latitude=54.850400,
                    longitude=83.098000,
                ),
                reviews=[],
            )

        service = SyncService(
            session_factory,
            providers={
                ProviderType.TWOGIS: _FakeProvider(ProviderType.TWOGIS, result_factory=src_2gis),
                ProviderType.GOOGLE: _FakeProvider(ProviderType.GOOGLE, result_factory=src_google),
            },
            geo_threshold_meters=400.0,
        )

        try:
            location, _ = await service.add_location_with_urls(
                org_name=org_name,
                location_name="Филиал 3",
                urls=[
                    "https://2gis.ru/novosibirsk/firm/777888999",
                    "https://www.google.com/maps/place/Test/?cid=999888777",
                ],
            )

            report = await service.sync_location(location.id)
            assert report.weighted_rating == Decimal("4.25")
            assert report.total_ratings_count == 400
            assert report.total_reviews_count == 35
            assert len(report.warnings) == 1
            assert report.warnings[0].code == "GEO_MISMATCH"

            async with session_factory() as session:
                refreshed = await get_location_with_sources(session, location.id)
                assert refreshed is not None
                assert refreshed.weighted_rating == Decimal("4.25")
                assert refreshed.total_ratings_count == 400
                assert len(refreshed.validation_warnings) == 1
                assert refreshed.validation_warnings[0]["code"] == "GEO_MISMATCH"
        finally:
            await _cleanup_org(session_factory, org_name)

    async def test_reviews_count_fallback_counts_non_empty_text_reviews(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_name = f"Test Org Fallback {uuid4()}"
        now_dt = datetime(2026, 3, 15, 14, 0, tzinfo=UTC)

        def google_no_reviews_count(
            place_id: str,
            url: str,
            *_args: object,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.GOOGLE,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("4.5"),
                    ratings_count=50,
                    reviews_count=None,
                ),
                reviews=[
                    NormalizedReview(
                        external_review_id="g-1",
                        rating=5,
                        text="Отличный сервис",
                        published_at=now_dt,
                    ),
                    NormalizedReview(
                        external_review_id="g-2",
                        rating=4,
                        text="Хорошо",
                        published_at=now_dt - timedelta(hours=1),
                    ),
                    NormalizedReview(
                        external_review_id="g-3",
                        rating=5,
                        text=None,
                        published_at=now_dt - timedelta(hours=2),
                    ),
                ],
            )

        service = SyncService(
            session_factory,
            providers={
                ProviderType.GOOGLE: _FakeProvider(
                    ProviderType.GOOGLE,
                    result_factory=google_no_reviews_count,
                ),
            },
        )

        try:
            location, _ = await service.add_location_with_urls(
                org_name=org_name,
                location_name="Филиал 4",
                urls=["https://www.google.com/maps/place/Test/?cid=555666777"],
            )

            report = await service.sync_location(location.id)
            assert report.sources[0].reviews_count == 2
            assert report.total_reviews_count == 2

            async with session_factory() as session:
                refreshed = await get_location_with_sources(session, location.id)
                assert refreshed is not None
                assert refreshed.sources[0].reviews_count == 2
                assert refreshed.total_reviews_count == 2
        finally:
            await _cleanup_org(session_factory, org_name)

    async def test_persists_rating_breakdown_metadata_address_and_discovers_branches(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_name = f"Test Org Metadata {uuid4()}"
        base_id = random.randint(910000000000000, 989999999999999)
        id_main = str(base_id)
        id_second = str(base_id + 1)

        def rich_2gis(place_id: str, url: str, *_args: object) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.TWOGIS,
                    external_place_id=place_id,
                    canonical_url=url,
                    rating=Decimal("4.8"),
                    ratings_count=100,
                    reviews_count=120,
                    parsed_address="Новосибирск, улица Никитина, 62",
                    latitude=55.012088,
                    longitude=82.96052,
                    rating_breakdown={"1": 2, "2": 3, "3": 5, "4": 20, "5": 70},
                    metadata=SourceMetadata(
                        external_org_id="org-999",
                        org_name=org_name,
                        branch_count=2,
                        average_check_rub=850,
                        average_check_text="Средний чек 850 ₽",
                        rubrics=["Суши-бары"],
                        facts=[ReviewFact(name="роллы")],
                        emojis={"fire": 3},
                    ),
                ),
                reviews=[],
            )

        fixtures_dir = Path(__file__).parent / "fixtures"
        byid_data = json.loads(
            (fixtures_dir / "twogis_catalog_byid_sample.json").read_text("utf-8")
        )
        byid_data["result"]["items"][0]["id"] = id_main
        branches_data = json.loads(
            (fixtures_dir / "twogis_catalog_branches_sample.json").read_text("utf-8")
        )
        branches_data["result"]["items"] = [
            {**branches_data["result"]["items"][0], "id": id_main},
            {**branches_data["result"]["items"][1], "id": id_second},
        ]

        def cat_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "items/byid" in url:
                return httpx.Response(200, json=byid_data)
            if "3.0/items" in url:
                return httpx.Response(200, json=branches_data)
            return httpx.Response(404)

        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(cat_handler)) as client:
                twogis_provider = TwoGisProvider(catalog_api_key="cat-key", client=client)
                # Use fake fetch for sync_location while keeping real discover_branches
                service = SyncService(
                    session_factory,
                    providers={ProviderType.TWOGIS: _FakeProvider(ProviderType.TWOGIS, rich_2gis)},
                )
                location, _ = await service.add_location_with_urls(
                    org_name=org_name,
                    location_name="Главный филиал",
                    urls=[f"https://2gis.ru/novosibirsk/firm/{id_main}"],
                )
                await service.sync_location(location.id)

                async with session_factory() as session:
                    refreshed = await get_location_with_sources(session, location.id)
                    assert refreshed is not None
                    assert refreshed.address == "Новосибирск, улица Никитина, 62"
                    src = refreshed.sources[0]
                    assert src.rating_breakdown == {"1": 2, "2": 3, "3": 5, "4": 20, "5": 70}
                    assert src.source_metadata["average_check_rub"] == 850
                    assert src.source_metadata["facts"][0]["name"] == "роллы"

                exported = await service.export_location_payload(location.id)
                assert exported["sources"][0]["rating_breakdown"]["5"] == 70
                assert exported["sources"][0]["source_metadata"]["average_check_rub"] == 850

                discovery_service = SyncService(
                    session_factory,
                    providers={ProviderType.TWOGIS: twogis_provider},
                )
                resolved_org, candidates, created_1 = await discovery_service.discover_branches(
                    str(location.id),
                    add_missing=True,
                )
                assert resolved_org == org_name
                assert len(candidates) == 2
                assert len(created_1) == 1

                _, _, created_2 = await discovery_service.discover_branches(
                    str(location.id),
                    add_missing=True,
                )
                assert created_2 == []
        finally:
            await _cleanup_org(session_factory, org_name)


def _build_test_review(
    review_id: str,
    *,
    rating: int = 5,
    text: str = "Отлично",
    published_at: datetime | None = None,
    official_reply: object | None = None,
):
    from datetime import UTC, datetime

    from reviews_agg.schemas.domain import NormalizedReview, OfficialReply

    reply_obj = official_reply if isinstance(official_reply, OfficialReply) else None
    return NormalizedReview(
        external_review_id=review_id,
        rating=rating,
        text=text,
        published_at=published_at or datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        author_name="Иван",
        official_reply=reply_obj,
    )


def _make_mutable_batch_provider():
    from decimal import Decimal

    from reviews_agg.db.models import ProviderType
    from reviews_agg.providers.base import BaseReviewProvider
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult

    class _MutableBatchProvider(BaseReviewProvider):
        def __init__(self) -> None:
            self.reviews = []
            self.summary = NormalizedSummary(
                provider=ProviderType.TWOGIS,
                external_place_id="70000001099990001",
                rating=Decimal("4.6"),
                ratings_count=100,
                reviews_count=2,
            )

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(reviews=list(self.reviews), summary=self.summary)

    return _MutableBatchProvider()


def _make_streaming_provider(
    pages_data, *, fail_at_offset: int | None = None, page_delay_sec: float = 0.0
):
    import asyncio

    from reviews_agg.providers.base import BaseReviewProvider, RateLimitError
    from reviews_agg.schemas.domain import ProviderFetchResult

    class _StreamingFakeProvider(BaseReviewProvider):
        supports_streaming = True

        def __init__(self) -> None:
            self.pages_data = pages_data
            self.fail_at_offset = fail_at_offset
            self.page_delay_sec = page_delay_sec
            self.seen_start_offsets: list[int] = []

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            self.seen_start_offsets.append(start_offset)
            for page in self.pages_data:
                if page.offset < start_offset:
                    continue
                if self.fail_at_offset is not None and page.offset == self.fail_at_offset:
                    raise RateLimitError("simulated rate limit")
                if self.page_delay_sec > 0:
                    await asyncio.sleep(self.page_delay_sec)
                yield page

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            reviews = [r for page in self.pages_data for r in page.reviews]
            summary = self.pages_data[0].summary if self.pages_data else None
            return ProviderFetchResult(reviews=reviews, summary=summary)

    return _StreamingFakeProvider()


async def test_review_history_versioning_unchanged_vs_updated(session_factory) -> None:
    from reviews_agg.db.models import ProviderType, ReviewChangeType, SyncMode
    from reviews_agg.repositories import list_review_history
    from reviews_agg.schemas.domain import OfficialReply

    org_name = "Test Org History Versioning"
    provider = _make_mutable_batch_provider()
    provider.reviews = [
        _build_test_review("rev-1", rating=5, text="Первоначальный текст"),
        _build_test_review("rev-2", rating=4, text="Хорошо"),
    ]
    service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})

    try:
        location, _ = await service.add_location_with_urls(
            org_name,
            "Точка История",
            ["https://2gis.ru/firm/70000001099990001"],
        )

        # First sync inserts reviews without history entries
        r1 = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert r1.sources[0].inserted == 2

        async with session_factory() as session:
            assert await list_review_history(session, location.id) == []

        # Second sync with identical payload records no updates and no history
        r2 = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert r2.sources[0].updated == 0

        async with session_factory() as session:
            assert await list_review_history(session, location.id) == []

        # Third sync updates rev-1 text and adds an official reply
        provider.reviews = [
            _build_test_review(
                "rev-1",
                rating=5,
                text="Обновленный текст",
                official_reply=OfficialReply(text="Спасибо за отзыв!"),
            ),
            _build_test_review("rev-2", rating=4, text="Хорошо"),
        ]
        r3 = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert r3.sources[0].updated == 1

        async with session_factory() as session:
            history = await list_review_history(session, location.id)
            assert len(history) == 1
            entry, prov = history[0]
            assert prov == ProviderType.TWOGIS
            assert entry.external_review_id == "rev-1"
            assert entry.change_type == ReviewChangeType.UPDATED
            assert set(entry.changed_fields) == {"text", "official_reply"}
            assert entry.old_text == "Первоначальный текст"
            assert entry.new_text == "Обновленный текст"
            assert entry.old_official_reply is None
            assert entry.new_official_reply is not None
            assert entry.new_official_reply["text"] == "Спасибо за отзыв!"
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_source_snapshots_append_only(session_factory) -> None:
    from decimal import Decimal

    from reviews_agg.db.models import ProviderType, SyncMode
    from reviews_agg.repositories import get_previous_and_latest_snapshots, list_source_snapshots
    from reviews_agg.schemas.domain import NormalizedSummary

    org_name = "Test Org Snapshots"
    provider = _make_mutable_batch_provider()
    provider.reviews = [_build_test_review("snap-1", rating=5, text="Норм")]
    service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Точка Снимки",
            ["https://2gis.ru/firm/70000001099990002"],
        )
        source_id = sources[0].id

        provider.summary = NormalizedSummary(
            provider=ProviderType.TWOGIS,
            external_place_id="70000001099990002",
            rating=Decimal("4.6"),
            ratings_count=100,
            reviews_count=10,
        )
        await service.sync_location(location.id, mode=SyncMode.DELTA)

        provider.summary = NormalizedSummary(
            provider=ProviderType.TWOGIS,
            external_place_id="70000001099990002",
            rating=Decimal("4.8"),
            ratings_count=110,
            reviews_count=12,
        )
        await service.sync_location(location.id, mode=SyncMode.DELTA)

        async with session_factory() as session:
            snapshots = await list_source_snapshots(session, source_id)
            assert len(snapshots) == 2
            prev, latest = await get_previous_and_latest_snapshots(session, source_id)
            assert prev is not None and latest is not None
            assert prev.rating == Decimal("4.6")
            assert prev.ratings_count == 100
            assert latest.rating == Decimal("4.8")
            assert latest.ratings_count == 110
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_soft_delete_and_restore_on_full_sync(session_factory) -> None:
    from sqlalchemy import select

    from reviews_agg.db.models import ProviderType, Review, ReviewChangeType, SyncMode
    from reviews_agg.repositories import list_review_history

    org_name = "Test Org Soft Delete"
    provider = _make_mutable_batch_provider()
    provider.reviews = [
        _build_test_review("sd-1", rating=5, text="Остался"),
        _build_test_review("sd-2", rating=2, text="Исчезнет временно"),
    ]
    service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Точка Мягкое Удаление",
            ["https://2gis.ru/firm/70000001099990003"],
        )
        source_id = sources[0].id

        await service.sync_location(location.id, mode=SyncMode.FULL)

        # sd-2 disappears during next FULL sync
        provider.reviews = [_build_test_review("sd-1", rating=5, text="Остался")]
        report_del = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert report_del.sources[0].deleted == 1

        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Review).where(
                        Review.location_source_id == source_id,
                        Review.external_review_id == "sd-2",
                    )
                )
            ).scalar_one()
            assert row.is_deleted_at_source is True
            assert row.deleted_at_source_at is not None

            history = await list_review_history(session, location.id)
            assert any(h.change_type == ReviewChangeType.DELETED_AT_SOURCE for h, _ in history)

        # sd-2 reappears on subsequent sync -> restored
        provider.reviews = [
            _build_test_review("sd-1", rating=5, text="Остался"),
            _build_test_review("sd-2", rating=2, text="Исчезнет временно"),
        ]
        await service.sync_location(location.id, mode=SyncMode.FULL)

        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Review).where(
                        Review.location_source_id == source_id,
                        Review.external_review_id == "sd-2",
                    )
                )
            ).scalar_one()
            assert row.is_deleted_at_source is False
            assert row.deleted_at_source_at is None

            history = await list_review_history(session, location.id)
            assert any(h.change_type == ReviewChangeType.RESTORED_AT_SOURCE for h, _ in history)
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_streaming_resume_after_mid_pagination_error(session_factory) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import LocationSource, ProviderType, Review, SyncMode, SyncStatus
    from reviews_agg.providers.base import ReviewPage
    from reviews_agg.schemas.domain import NormalizedSummary

    org_name = "Test Org Streaming Resume"
    summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id="70000001099990004",
        rating=Decimal("4.7"),
        ratings_count=50,
        reviews_count=5,
    )
    pages = [
        ReviewPage(
            reviews=[_build_test_review("p1"), _build_test_review("p2")],
            offset=0,
            next_offset=2,
            has_more=True,
            summary=summary,
        ),
        ReviewPage(
            reviews=[_build_test_review("p3"), _build_test_review("p4")],
            offset=2,
            next_offset=4,
            has_more=True,
            summary=summary,
        ),
        ReviewPage(
            reviews=[_build_test_review("p5")],
            offset=4,
            next_offset=5,
            has_more=False,
            summary=summary,
        ),
    ]
    provider = _make_streaming_provider(pages, fail_at_offset=2)
    service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Точка Чекпоинт",
            ["https://2gis.ru/firm/70000001099990004"],
        )
        source_id = sources[0].id

        # Run 1 fails at offset 2 -> page 1 saved, checkpoint stays at 2
        r1 = await service.sync_location(location.id, mode=SyncMode.FULL)
        src1 = r1.sources[0]
        assert src1.status == SyncStatus.PARTIAL
        assert src1.pages_processed == 1
        assert src1.backfill_completed is False
        assert src1.backfill_offset == 2

        async with session_factory() as session:
            saved_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(saved_ids) == ["p1", "p2"]
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_offset == 2
            assert db_source.backfill_completed is False

        # Run 2 resumes automatically from offset 2 and finishes backfill
        provider.fail_at_offset = None
        r2 = await service.sync_location(location.id, mode=SyncMode.DELTA)
        src2 = r2.sources[0]
        assert provider.seen_start_offsets == [0, 2]
        assert src2.status == SyncStatus.SUCCESS
        assert src2.stop_reason == "completed"
        assert src2.pages_processed == 2
        assert src2.backfill_completed is True
        assert src2.backfill_offset == 0

        async with session_factory() as session:
            saved_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(saved_ids) == ["p1", "p2", "p3", "p4", "p5"]
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_completed is True
            assert db_source.backfill_offset == 0
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_streaming_time_budget_exceeded_partial_then_complete(session_factory) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import LocationSource, ProviderType, Review, SyncMode, SyncStatus
    from reviews_agg.providers.base import ReviewPage
    from reviews_agg.schemas.domain import NormalizedSummary

    org_name = "Test Org Time Budget"
    summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id="70000001099990005",
        rating=Decimal("4.9"),
        ratings_count=30,
        reviews_count=5,
    )
    pages = [
        ReviewPage(
            reviews=[_build_test_review("tb1"), _build_test_review("tb2")],
            offset=0,
            next_offset=2,
            has_more=True,
            summary=summary,
        ),
        ReviewPage(
            reviews=[_build_test_review("tb3"), _build_test_review("tb4")],
            offset=2,
            next_offset=4,
            has_more=True,
            summary=summary,
        ),
        ReviewPage(
            reviews=[_build_test_review("tb5")],
            offset=4,
            next_offset=5,
            has_more=False,
            summary=summary,
        ),
    ]
    provider = _make_streaming_provider(pages, page_delay_sec=0.06)
    service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Точка Лимит Времени",
            ["https://2gis.ru/firm/70000001099990005"],
        )
        source_id = sources[0].id

        # Page 1 sleeps 0.06s >= budget 0.04s -> cleanly stops after page 1
        r1 = await service.sync_location(location.id, mode=SyncMode.FULL, time_budget_sec=0.04)
        src1 = r1.sources[0]
        assert src1.status == SyncStatus.PARTIAL
        assert src1.stop_reason == "time_budget_exceeded"
        assert src1.pages_processed == 1
        assert src1.backfill_completed is False
        assert src1.backfill_offset == 2

        # Next delta sync without budget completes remaining pages
        provider.page_delay_sec = 0.0
        r2 = await service.sync_location(location.id, mode=SyncMode.DELTA)
        src2 = r2.sources[0]
        assert provider.seen_start_offsets == [0, 2]
        assert src2.status == SyncStatus.SUCCESS
        assert src2.stop_reason == "completed"
        assert src2.backfill_completed is True

        async with session_factory() as session:
            saved_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(saved_ids) == ["tb1", "tb2", "tb3", "tb4", "tb5"]
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_completed is True
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_limited_view_prevents_false_soft_delete_and_records_snapshot(
    session_factory,
) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import (
        LocationSource,
        ProviderType,
        Review,
        SyncMode,
        SyncStatus,
    )
    from reviews_agg.providers.base import BaseReviewProvider, ReviewPage
    from reviews_agg.repositories import list_source_snapshots
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult, SourceMetadata

    org_name = "Test Org Google Limited View"
    ftid = "0x42dfe6053ac00eed:0xdc1b695ea2566660"
    summary = NormalizedSummary(
        provider=ProviderType.GOOGLE,
        external_place_id=ftid,
        rating=Decimal("3.4"),
        ratings_count=22,
        rating_breakdown={"1": 8, "2": 0, "3": 1, "4": 1, "5": 12},
        metadata=SourceMetadata(extra={"limited_view": True}),
    )

    class _SwitchableGoogleProvider(BaseReviewProvider):
        supports_streaming = True

        def __init__(self) -> None:
            self.pages: list[ReviewPage] = []

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            for page in self.pages:
                yield page

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(summary=summary, reviews=[])

    provider = _SwitchableGoogleProvider()
    provider.pages = [
        ReviewPage(
            reviews=[_build_test_review(f"g{i}") for i in range(1, 11)],
            offset=0,
            next_offset=10,
            has_more=False,
            summary=summary,
            limited_view=False,
        )
    ]
    service = SyncService(session_factory, providers={ProviderType.GOOGLE: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Восток Суши",
            [
                "https://www.google.com/maps/place/Vostok/@55.0121,82.9603,17z/"
                f"data=!3m1!4b1!4m6!3m5!1s{ftid}!8m2!3d55.0121019!4d82.9603485"
            ],
        )
        source_id = sources[0].id

        # Seed 10 existing active reviews from an authenticated sync
        seed_report = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert seed_report.sources[0].status == SyncStatus.SUCCESS

        # Next FULL sync hits Limited View returning only 5 reviews -> must NOT delete g6..g10!
        provider.pages = [
            ReviewPage(
                reviews=[_build_test_review(f"g{i}") for i in range(1, 6)],
                offset=0,
                next_offset=5,
                has_more=False,
                summary=summary,
                limited_view=True,
            )
        ]
        lv_report = await service.sync_location(location.id, mode=SyncMode.FULL)
        src_report = lv_report.sources[0]
        assert src_report.status == SyncStatus.PARTIAL
        assert src_report.stop_reason == "limited_view_sign_in_required"
        assert src_report.error_code == "LIMITED_VIEW"
        assert src_report.deleted == 0
        assert src_report.backfill_completed is False

        async with session_factory() as session:
            active_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id,
                            Review.is_deleted_at_source.is_(False),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(active_ids) == 10

            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_completed is False
            assert db_source.rating_breakdown == {"1": 8, "2": 0, "3": 1, "4": 1, "5": 12}

            snapshots = await list_source_snapshots(session, source_id)
            assert len(snapshots) == 2
            assert snapshots[0].rating_breakdown == {"1": 8, "2": 0, "3": 1, "4": 1, "5": 12}
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_streaming_resumes_by_backfill_cursor(session_factory) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import (
        LocationSource,
        ProviderType,
        Review,
        SyncMode,
        SyncStatus,
    )
    from reviews_agg.providers.base import BaseReviewProvider, RateLimitError, ReviewPage
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult

    org_name = "Test Org Google Cursor Resume"
    ftid = "0x42dfe5d70929fe29:0x7a2c36c7e5440038"
    summary = NormalizedSummary(
        provider=ProviderType.GOOGLE,
        external_place_id=ftid,
        rating=Decimal("4.4"),
        ratings_count=779,
    )

    class _CursorGoogleProvider(BaseReviewProvider):
        supports_streaming = True

        def __init__(self) -> None:
            self.fail_on_page2 = True
            self.seen_start_cursors: list[str | None] = []

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            self.seen_start_cursors.append(start_cursor)
            if start_cursor is None:
                yield ReviewPage(
                    reviews=[_build_test_review("c1"), _build_test_review("c2")],
                    offset=0,
                    next_offset=2,
                    has_more=True,
                    summary=summary,
                    next_cursor="token_page_2",
                )
                if self.fail_on_page2:
                    raise RateLimitError("simulated page 2 failure")
                yield ReviewPage(
                    reviews=[_build_test_review("c3")],
                    offset=2,
                    next_offset=3,
                    has_more=False,
                    next_cursor=None,
                )
            elif start_cursor == "token_page_2":
                yield ReviewPage(
                    reviews=[_build_test_review("c3"), _build_test_review("c4")],
                    offset=start_offset,
                    next_offset=start_offset + 2,
                    has_more=False,
                    summary=summary,
                    next_cursor=None,
                )

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(summary=summary, reviews=[])

    provider = _CursorGoogleProvider()
    service = SyncService(session_factory, providers={ProviderType.GOOGLE: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Чашка Кофе",
            [
                "https://www.google.com/maps/place/Chashka/@55.0233,82.9227,17z/"
                f"data=!3m1!4b1!4m6!3m5!1s{ftid}!8m2!3d55.0233303!4d82.9227931"
            ],
        )
        source_id = sources[0].id

        # Run 1 fails after page 1 -> backfill_cursor saved as "token_page_2"
        r1 = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert r1.sources[0].status == SyncStatus.PARTIAL

        async with session_factory() as session:
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_cursor == "token_page_2"
            assert db_source.backfill_completed is False

        # Run 2 in DELTA mode resumes from saved backfill_cursor and clears it on completion
        provider.fail_on_page2 = False
        r2 = await service.sync_location(location.id, mode=SyncMode.DELTA)
        assert r2.sources[0].status == SyncStatus.SUCCESS
        assert r2.sources[0].stop_reason == "completed"
        assert r2.sources[0].backfill_completed is True
        assert provider.seen_start_cursors == [None, "token_page_2"]

        async with session_factory() as session:
            saved_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(saved_ids) == ["c1", "c2", "c3", "c4"]
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_cursor is None
            assert db_source.backfill_completed is True
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_add_source_to_location_computes_geo_mismatch_warnings(session_factory) -> None:
    from reviews_agg.db.models import Location, ProviderType
    from reviews_agg.repositories import get_location_with_sources

    org_name = "Test Org Add Source Geo"
    service = SyncService(session_factory, geo_threshold_meters=400.0)

    try:
        location, _ = await service.add_location_with_urls(
            org_name,
            "Точка Мультисорс",
            ["https://2gis.ru/novosibirsk/firm/70000001097251498/82.942606,55.010652"],
        )

        # ~600m north of 55.010652
        google_url = (
            "https://www.google.com/maps/place/Test/@55.0160,82.9426,17z/"
            "data=!3m1!4b1!4m6!3m5!1s0x42df0001:0x0002!8m2!3d55.01605!4d82.942606"
        )
        added_source, warnings = await service.add_source_to_location(location.id, google_url)
        assert added_source.provider == ProviderType.GOOGLE
        assert len(warnings) == 1
        assert warnings[0].code == "GEO_MISMATCH"
        assert warnings[0].distance_meters > 400.0

        async with session_factory() as session:
            refreshed = await get_location_with_sources(session, location.id)
            assert isinstance(refreshed, Location)
            assert len(refreshed.sources) == 2
            assert len(refreshed.validation_warnings) == 1
            assert refreshed.validation_warnings[0]["code"] == "GEO_MISMATCH"
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_sync_organization_only_unsynced(session_factory) -> None:
    from decimal import Decimal

    from reviews_agg.db.models import ProviderType, SyncMode, SyncStatus
    from reviews_agg.providers.base import BaseReviewProvider
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult

    org_name = "Test Org Sync Only Unsynced"

    class _SimpleProvider(BaseReviewProvider):
        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(
                summary=NormalizedSummary(
                    provider=ProviderType.TWOGIS,
                    external_place_id=external_place_id,
                    rating=Decimal("4.7"),
                    ratings_count=10,
                    reviews_count=1,
                ),
                reviews=[_build_test_review(f"rev-{external_place_id}")],
            )

    service = SyncService(session_factory, providers={ProviderType.TWOGIS: _SimpleProvider()})

    try:
        loc_a, _ = await service.add_location_with_urls(
            org_name,
            "Филиал А",
            ["https://2gis.ru/firm/70000001099980001"],
        )
        loc_b, _ = await service.add_location_with_urls(
            org_name,
            "Филиал Б",
            ["https://2gis.ru/firm/70000001099980002"],
        )

        # Sync only Branch A first
        await service.sync_location(loc_a.id, mode=SyncMode.FULL)

        # sync_organization(..., only_unsynced=True) must sync only Branch B
        org_results = await service.sync_organization(
            org_name,
            mode=SyncMode.DELTA,
            only_unsynced=True,
        )
        assert len(org_results) == 1
        synced_loc, report = org_results[0]
        assert synced_loc.id == loc_b.id
        assert report.overall_status == SyncStatus.SUCCESS

        # Second call with only_unsynced=True should find nothing left to sync
        empty_results = await service.sync_organization(org_name, only_unsynced=True)
        assert empty_results == []
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_incomplete_google_pagination_never_marks_completed(session_factory) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import LocationSource, ProviderType, Review, SyncMode, SyncStatus
    from reviews_agg.providers.base import BaseReviewProvider, ReviewPage
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult

    org_name = "Test Org Incomplete Pagination"
    summary = NormalizedSummary(
        provider=ProviderType.GOOGLE,
        external_place_id="cid:980351204175102844",
        canonical_url="https://www.google.com/maps?cid=980351204175102844",
        rating=Decimal("4.9"),
        ratings_count=1174,
    )

    class _CutOffGoogleProvider(BaseReviewProvider):
        supports_streaming = True

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            yield ReviewPage(
                reviews=[_build_test_review(f"cut-{i}") for i in range(1, 11)],
                offset=0,
                next_offset=10,
                has_more=True,
                summary=summary,
                next_cursor="CURSOR_PAGE_2",
                limited_view=False,
            )

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(summary=summary, reviews=[])

    service = SyncService(session_factory, providers={ProviderType.GOOGLE: _CutOffGoogleProvider()})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Сыроварня Тест",
            ["https://www.google.com/maps?cid=980351204175102844"],
        )
        source_id = sources[0].id

        report = await service.sync_location(location.id, mode=SyncMode.FULL)
        src_report = report.sources[0]
        assert src_report.fetched == 10
        assert src_report.status == SyncStatus.PARTIAL
        assert src_report.stop_reason == "incomplete_pagination"
        assert src_report.backfill_completed is False
        assert src_report.deleted == 0

        async with session_factory() as session:
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_completed is False
            assert db_source.backfill_offset == 10
            assert db_source.backfill_cursor == "CURSOR_PAGE_2"

            saved_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(saved_ids) == 10
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_google_max_reviews_preserves_backfill_cursor_and_resumes(session_factory) -> None:
    from decimal import Decimal

    from reviews_agg.db.models import LocationSource, ProviderType, SyncMode, SyncStatus
    from reviews_agg.providers.base import BaseReviewProvider, ReviewPage
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult

    org_name = "Test Org Google Max Reviews Resume"
    summary = NormalizedSummary(
        provider=ProviderType.GOOGLE,
        external_place_id="cid:980351204175102999",
        canonical_url="https://www.google.com/maps?cid=980351204175102999",
        rating=Decimal("4.8"),
        ratings_count=200,
    )

    class _PagedGoogleProvider(BaseReviewProvider):
        supports_streaming = True

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            if start_offset == 0:
                yield ReviewPage(
                    reviews=[_build_test_review(f"mr-{i}") for i in range(1, 3)],
                    offset=0,
                    next_offset=2,
                    has_more=True,
                    summary=summary,
                    next_cursor="CUR_2",
                    limited_view=False,
                )
            else:
                yield ReviewPage(
                    reviews=[_build_test_review(f"mr-{i}") for i in range(3, 5)],
                    offset=2,
                    next_offset=4,
                    has_more=False,
                    summary=summary,
                    next_cursor=None,
                    limited_view=False,
                )

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(summary=summary, reviews=[])

    service = SyncService(session_factory, providers={ProviderType.GOOGLE: _PagedGoogleProvider()})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Точка Курсор",
            ["https://www.google.com/maps?cid=980351204175102999"],
        )
        source_id = sources[0].id

        r1 = await service.sync_location(location.id, mode=SyncMode.FULL, max_reviews=2)
        s1 = r1.sources[0]
        assert s1.status == SyncStatus.SUCCESS
        assert s1.stop_reason == "max_reviews"
        assert s1.backfill_completed is False
        assert s1.inserted == 2

        async with session_factory() as session:
            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_offset == 2
            assert db_source.backfill_cursor == "CUR_2"

        r2 = await service.sync_location(location.id, mode=SyncMode.DELTA, max_reviews=2)
        s2 = r2.sources[0]
        assert s2.status == SyncStatus.SUCCESS
        assert s2.stop_reason == "completed"
        assert s2.backfill_completed is True
        assert s2.inserted == 2
        assert s2.updated == 0
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_yandex_source_capped_prevents_false_soft_delete(session_factory) -> None:
    from decimal import Decimal

    from sqlalchemy import select

    from reviews_agg.db.models import (
        LocationSource,
        ProviderType,
        Review,
        SyncMode,
        SyncStatus,
    )
    from reviews_agg.providers.base import BaseReviewProvider, ReviewPage
    from reviews_agg.repositories import list_source_snapshots
    from reviews_agg.schemas.domain import NormalizedSummary, ProviderFetchResult, SourceMetadata

    org_name = "Test Org Yandex Offset Cap"
    oid = "209669242317"
    summary = NormalizedSummary(
        provider=ProviderType.YANDEX,
        external_place_id=oid,
        canonical_url=f"https://yandex.ru/maps/org/syrovarnya/{oid}/",
        rating=Decimal("5.00"),
        ratings_count=7066,
        reviews_count=2718,
        metadata=SourceMetadata(extra={"history_capped": True, "history_cap_limit": 600}),
    )

    class _CappedYandexProvider(BaseReviewProvider):
        supports_streaming = True

        def __init__(self) -> None:
            self.pages: list[ReviewPage] = []

        async def iter_pages(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            start_offset: int = 0,
            start_cursor: str | None = None,
            since_dt=None,
            max_reviews=None,
        ):
            for page in self.pages:
                yield page

        async def fetch(
            self,
            external_place_id: str,
            canonical_url: str,
            *,
            since_dt=None,
            max_reviews=None,
        ) -> ProviderFetchResult:
            return ProviderFetchResult(summary=summary, reviews=[])

    provider = _CappedYandexProvider()
    provider.pages = [
        ReviewPage(
            reviews=[_build_test_review(f"y{i}") for i in range(1, 11)],
            offset=0,
            next_offset=10,
            has_more=False,
            summary=summary,
        )
    ]
    service = SyncService(session_factory, providers={ProviderType.YANDEX: provider})

    try:
        location, sources = await service.add_location_with_urls(
            org_name,
            "Сыроварня",
            [f"https://yandex.ru/maps/org/syrovarnya/{oid}/?ll=82.904440%2C55.029952&z=16"],
        )
        source_id = sources[0].id

        seed_report = await service.sync_location(location.id, mode=SyncMode.FULL)
        assert seed_report.sources[0].status == SyncStatus.SUCCESS

        # Next FULL sync hits Yandex 600-offset cap -> must NOT delete y6..y10!
        provider.pages = [
            ReviewPage(
                reviews=[_build_test_review(f"y{i}") for i in range(1, 6)],
                offset=0,
                next_offset=5,
                has_more=False,
                summary=summary,
                source_capped=True,
                source_cap_reason="yandex_offset_limit_600",
            )
        ]
        cap_report = await service.sync_location(location.id, mode=SyncMode.FULL)
        src_report = cap_report.sources[0]
        assert src_report.status == SyncStatus.PARTIAL
        assert src_report.stop_reason == "yandex_offset_limit_600"
        assert src_report.error_code == "SOURCE_OFFSET_LIMIT"
        assert src_report.deleted == 0
        assert src_report.backfill_completed is True
        assert src_report.backfill_offset == 0

        async with session_factory() as session:
            active_ids = list(
                (
                    await session.execute(
                        select(Review.external_review_id).where(
                            Review.location_source_id == source_id,
                            Review.is_deleted_at_source.is_(False),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(active_ids) == 10

            db_source = await session.get(LocationSource, source_id)
            assert db_source is not None
            assert db_source.backfill_completed is True
            assert db_source.backfill_offset == 0
            assert db_source.backfill_cursor is None

            snapshots = await list_source_snapshots(session, source_id)
            assert len(snapshots) == 2
    finally:
        await _cleanup_org(session_factory, org_name)
