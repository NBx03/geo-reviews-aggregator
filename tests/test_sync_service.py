"""Integration tests for SyncService and repositories against live PostgreSQL."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from reviews_agg.config import settings
from reviews_agg.db.models import Organization, ProviderType, SyncMode, SyncStatus
from reviews_agg.providers.base import BaseReviewProvider, CaptchaRequiredError
from reviews_agg.repositories import get_location_with_sources, list_reviews, list_sync_runs
from reviews_agg.schemas.domain import (
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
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
