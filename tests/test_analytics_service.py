"""Integration tests for AnalyticsService and CLI smoke tests."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from reviews_agg.cli import app
from reviews_agg.config import settings
from reviews_agg.db.models import Organization, ProviderType, SyncMode
from reviews_agg.providers.base import BaseReviewProvider
from reviews_agg.schemas.domain import (
    NormalizedReview,
    NormalizedSummary,
    OfficialReply,
    ProviderFetchResult,
    ReviewFact,
    SourceMetadata,
)
from reviews_agg.services import AnalyticsService, SyncService


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create a per-test NullPool async engine to avoid event-loop mismatch."""
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _cleanup_org(
    session_factory: async_sessionmaker[AsyncSession],
    org_name: str,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await session.execute(delete(Organization).where(Organization.name == org_name))


class _MutableAnalyticsProvider(BaseReviewProvider):
    def __init__(self, external_place_id: str) -> None:
        self.external_place_id = external_place_id
        self.reviews: list[NormalizedReview] = []
        self.summary = NormalizedSummary(
            provider=ProviderType.TWOGIS,
            external_place_id=external_place_id,
            rating=Decimal("4.5"),
            ratings_count=100,
            reviews_count=10,
        )

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        return ProviderFetchResult(reviews=list(self.reviews), summary=self.summary)


def _review(
    review_id: str,
    rating: int,
    text: str,
    *,
    published_at: datetime | None = None,
    reply_text: str | None = None,
) -> NormalizedReview:
    return NormalizedReview(
        external_review_id=review_id,
        rating=rating,
        text=text,
        published_at=published_at or datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        author_name="Гость",
        official_reply=OfficialReply(text=reply_text) if reply_text else None,
    )


async def test_get_location_insights_full_analytics(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = "Test Analytics Insights Org"
    place_id = "70000001099880001"
    provider = _MutableAnalyticsProvider(place_id)
    sync_service = SyncService(session_factory, providers={ProviderType.TWOGIS: provider})
    analytics = AnalyticsService(session_factory)

    meta = SourceMetadata(
        average_check_rub=1200,
        average_check_text="Средний чек 1200 ₽",
        rubrics=["Кафе", "Кофейня"],
        schedule_summary="Ежедневно 09:00–22:00",
        branch_count=3,
        ai_summary="Гости хвалят кофе и быстрое обслуживание.",
        facts=[ReviewFact(name="Кофе", positive_count=15, negative_count=1, total_count=16)],
        emojis={"coffee": 8},
    )

    provider.summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id=place_id,
        rating=Decimal("4.5"),
        ratings_count=100,
        reviews_count=10,
        rating_breakdown={"5": 70, "4": 20, "3": 5, "2": 3, "1": 2},
        metadata=meta,
    )
    provider.reviews = [
        _review("r-neg-2", 2, "Долго ждали заказ", published_at=datetime(2026, 3, 2, tzinfo=UTC)),
        _review("r-neg-3", 3, "Прохладный суп", published_at=datetime(2026, 3, 3, tzinfo=UTC)),
        _review("r-replied-1", 1, "Плохо", reply_text="Извините, исправимся"),
        _review("r-pos-5", 5, "Всё супер!"),
        _review("r-vanished", 1, "Удалённый на площадке негатив"),
    ]

    try:
        location, _ = await sync_service.add_location_with_urls(
            org_name,
            "Филиал Аналитика",
            [f"https://2gis.ru/firm/{place_id}"],
        )
        await sync_service.sync_location(location.id, mode=SyncMode.FULL)

        # Second FULL sync: rating/counts grow and r-vanished is soft-deleted
        provider.summary = NormalizedSummary(
            provider=ProviderType.TWOGIS,
            external_place_id=place_id,
            rating=Decimal("4.7"),
            ratings_count=110,
            reviews_count=12,
            rating_breakdown={"5": 70, "4": 20, "3": 5, "2": 3, "1": 2},
            metadata=meta,
        )
        provider.reviews = [r for r in provider.reviews if r.external_review_id != "r-vanished"]
        await sync_service.sync_location(location.id, mode=SyncMode.FULL)

        insights = await analytics.get_location_insights(location.id)

        assert insights.organization_name == org_name
        assert insights.weighted_rating == Decimal("4.70")
        assert insights.average_check_rub == 1200
        assert insights.ai_summary == "Гости хвалят кофе и быстрое обслуживание."
        assert len(insights.facts) == 1
        assert insights.facts[0].name == "Кофе"
        assert insights.emojis == {"coffee": 8}

        assert [b.stars for b in insights.rating_distribution] == [5, 4, 3, 2, 1]
        assert [b.share_percent for b in insights.rating_distribution] == [
            70.0,
            20.0,
            5.0,
            3.0,
            2.0,
        ]

        delta = insights.dynamics[ProviderType.TWOGIS]
        assert delta.snapshots_total == 2
        assert delta.rating_delta == Decimal("0.20")
        assert delta.ratings_count_delta == 10
        assert delta.reviews_count_delta == 2

        assert insights.unanswered_negative_count == 2
        assert [item.rating for item in insights.attention_reviews] == [3, 2]
        assert insights.deleted_reviews_count == 1
        assert len(insights.recent_history) == 1
        assert insights.recent_history[0].change_type == "deleted_at_source"
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_get_organization_summary_comparison_and_lookup(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = "Test Analytics Network Org"
    place_1 = "70000001099880011"
    place_2 = "70000001099880012"
    p1 = _MutableAnalyticsProvider(place_1)
    p2 = _MutableAnalyticsProvider(place_2)

    p1.summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id=place_1,
        rating=Decimal("4.8"),
        ratings_count=100,
        reviews_count=20,
        metadata=SourceMetadata(average_check_rub=1500),
    )
    p1.reviews = [_review("b1-pos", 5, "Отлично")]

    p2.summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id=place_2,
        rating=Decimal("4.2"),
        ratings_count=50,
        reviews_count=10,
        metadata=SourceMetadata(average_check_rub=900),
    )
    p2.reviews = [
        _review("b2-neg1", 2, "Медленно"),
        _review("b2-neg2", 1, "Холодно"),
    ]

    s1 = SyncService(session_factory, providers={ProviderType.TWOGIS: p1})
    s2 = SyncService(session_factory, providers={ProviderType.TWOGIS: p2})
    analytics = AnalyticsService(session_factory)

    try:
        loc1, _ = await s1.add_location_with_urls(
            org_name,
            "Филиал Центр",
            [f"https://2gis.ru/firm/{place_1}"],
        )
        loc2, _ = await s2.add_location_with_urls(
            org_name,
            "Филиал Юг",
            [f"https://2gis.ru/firm/{place_2}"],
        )
        await s1.sync_location(loc1.id, mode=SyncMode.FULL)
        await s2.sync_location(loc2.id, mode=SyncMode.FULL)

        summary_by_name = await analytics.get_organization_summary("  test analytics network org ")
        summary_by_id = await analytics.get_organization_summary(
            str(summary_by_name.organization_id)
        )

        for summary in (summary_by_name, summary_by_id):
            assert summary.branches_count == 2
            assert summary.network_weighted_rating == Decimal("4.60")
            assert summary.network_total_ratings_count == 150
            assert summary.network_total_reviews_count == 30
            assert summary.average_check_min_rub == 900
            assert summary.average_check_max_rub == 1500
            assert summary.total_unanswered_negative_count == 2
            assert summary.best_branch_name == "Филиал Центр"
            assert summary.worst_branch_name == "Филиал Юг"
    finally:
        await _cleanup_org(session_factory, org_name)


def test_cli_help_and_json_smoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    for cmd in ("doctor", "discover-branches", "org-summary", "insights", "add-source", "sync-org"):
        res = runner.invoke(app, [cmd, "--help"])
        assert res.exit_code == 0

    auth_res = runner.invoke(app, ["auth", "google", "--help"])
    assert auth_res.exit_code == 0

    auth_ya_res = runner.invoke(app, ["auth", "yandex", "--help"])
    assert auth_ya_res.exit_code == 0

    from uuid import uuid4

    from reviews_agg.schemas.domain import LocationInsights, OrganizationSummary

    org_id = uuid4()
    loc_id = uuid4()

    async def _fake_org_summary(self, org_identifier: str) -> OrganizationSummary:
        return OrganizationSummary(
            organization_id=org_id,
            organization_name="Smoke Org",
            branches_count=1,
        )

    async def _fake_insights(self, location_id, **kwargs) -> LocationInsights:
        return LocationInsights(
            organization_name="Smoke Org",
            location_id=loc_id,
            location_name="Smoke Branch",
        )

    monkeypatch.setattr(AnalyticsService, "get_organization_summary", _fake_org_summary)
    monkeypatch.setattr(AnalyticsService, "get_location_insights", _fake_insights)

    org_res = runner.invoke(app, ["org-summary", "Smoke Org", "--json"])
    assert org_res.exit_code == 0
    assert json.loads(org_res.stdout)["organization_name"] == "Smoke Org"

    ins_res = runner.invoke(app, ["insights", str(loc_id), "--json"])
    assert ins_res.exit_code == 0
    assert json.loads(ins_res.stdout)["location_name"] == "Smoke Branch"


async def test_location_insights_sources_comparison_and_unsynced_branch_flag(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = "Test MultiSource Insights Org"
    twogis_id = "70000001099881111"
    google_id = "0x42dfe6053ac00eed:0xdc1b695ea2566660"

    p_2gis = _MutableAnalyticsProvider(twogis_id)
    p_2gis.summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id=twogis_id,
        rating=Decimal("4.8"),
        ratings_count=200,
        reviews_count=50,
        metadata=SourceMetadata(average_check_rub=300),
    )
    p_2gis.reviews = [_review("tg-1", 5, "Вкусно")]

    p_google = _MutableAnalyticsProvider(google_id)
    p_google.summary = NormalizedSummary(
        provider=ProviderType.GOOGLE,
        external_place_id=google_id,
        rating=Decimal("3.4"),
        ratings_count=22,
        reviews_count=5,
        metadata=SourceMetadata(
            average_check_rub=1500,
            average_check_text="~1500 ₽ (по 2 отзывам)",
            extra={
                "limited_view": True,
                "limited_view_reason": "Limited View",
                "sub_ratings_avg": {"Еда": 3.75, "Сервис": 2.6, "Атмосфера": 4.0},
            },
        ),
    )
    p_google.reviews = [_review("gg-1", 4, "Хорошо")]

    sync_service = SyncService(
        session_factory,
        providers={ProviderType.TWOGIS: p_2gis, ProviderType.GOOGLE: p_google},
    )
    analytics = AnalyticsService(session_factory)

    try:
        loc_synced, _ = await sync_service.add_location_with_urls(
            org_name,
            "Филиал Синхронизированный",
            [
                f"https://2gis.ru/firm/{twogis_id}",
                f"https://www.google.com/maps/place/Test/@55.01,82.96,17z/data=!3m1!4b1!4m6!3m5!1s{google_id}!8m2!3d55.0121!4d82.9603",
            ],
        )
        loc_unsynced, _ = await sync_service.add_location_with_urls(
            org_name,
            "Филиал Новый",
            ["https://2gis.ru/firm/70000001099882222"],
        )
        await sync_service.sync_location(loc_synced.id, mode=SyncMode.FULL)

        insights = await analytics.get_location_insights(loc_synced.id)
        by_provider = {row.provider: row for row in insights.sources}
        assert set(by_provider) == {ProviderType.TWOGIS, ProviderType.GOOGLE}
        assert by_provider[ProviderType.TWOGIS].average_check_rub == 300
        assert by_provider[ProviderType.TWOGIS].limited_view is False
        assert by_provider[ProviderType.GOOGLE].average_check_rub == 1500
        assert by_provider[ProviderType.GOOGLE].sub_ratings_avg == {
            "Еда": 3.75,
            "Сервис": 2.6,
            "Атмосфера": 4.0,
        }
        assert by_provider[ProviderType.GOOGLE].limited_view is True

        summary = await analytics.get_organization_summary(org_name)
        by_branch_id = {b.location_id: b for b in summary.branches}
        assert by_branch_id[loc_synced.id].is_synced is True
        assert by_branch_id[loc_unsynced.id].is_synced is False
    finally:
        await _cleanup_org(session_factory, org_name)


async def test_location_insights_merges_facts_across_2gis_and_yandex(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_name = "Test Merged Facts Insights Org"
    twogis_id = "70000001099883333"
    yandex_id = "67009334699"

    p_2gis = _MutableAnalyticsProvider(twogis_id)
    p_2gis.summary = NormalizedSummary(
        provider=ProviderType.TWOGIS,
        external_place_id=twogis_id,
        rating=Decimal("4.8"),
        ratings_count=200,
        reviews_count=50,
        rating_breakdown={"5": 150, "4": 30, "3": 10, "2": 5, "1": 5},
        metadata=SourceMetadata(
            facts=[
                ReviewFact(name="еда", positive_count=0, negative_count=0, total_count=0),
                ReviewFact(name="обслуживание", positive_count=0, negative_count=0, total_count=0),
            ]
        ),
    )
    p_2gis.reviews = [_review("tg-m1", 5, "Норм")]

    p_yandex = _MutableAnalyticsProvider(yandex_id)
    p_yandex.summary = NormalizedSummary(
        provider=ProviderType.YANDEX,
        external_place_id=yandex_id,
        rating=Decimal("4.8"),
        ratings_count=459,
        reviews_count=198,
        metadata=SourceMetadata(
            facts=[
                ReviewFact(name="Еда", positive_count=127, negative_count=36, total_count=169),
                ReviewFact(name="Доставка", positive_count=30, negative_count=5, total_count=35),
            ],
            extra={"history_capped": True, "history_cap_limit": 600},
        ),
    )
    p_yandex.reviews = [_review("ya-m1", 5, "Отлично")]

    sync_service = SyncService(
        session_factory,
        providers={ProviderType.TWOGIS: p_2gis, ProviderType.YANDEX: p_yandex},
    )
    analytics = AnalyticsService(session_factory)

    try:
        loc, _ = await sync_service.add_location_with_urls(
            org_name,
            "Суши Тест",
            [
                f"https://2gis.ru/firm/{twogis_id}",
                f"https://yandex.ru/maps/org/sushi_vostok/{yandex_id}/?ll=82.960539%2C55.011985&z=15",
            ],
        )
        await sync_service.sync_location(loc.id, mode=SyncMode.FULL)

        insights = await analytics.get_location_insights(loc.id)
        assert [f.name for f in insights.facts] == ["Еда", "Доставка", "обслуживание"]
        assert insights.facts[0].positive_count == 127
        assert insights.facts[0].negative_count == 36
        assert insights.facts[0].total_count == 169

        by_provider = {row.provider: row for row in insights.sources}
        assert by_provider[ProviderType.YANDEX].history_capped is True
        assert by_provider[ProviderType.YANDEX].history_cap_limit == 600
        assert insights.rating_breakdown_providers == [ProviderType.TWOGIS]
        assert insights.rating_breakdown_total == 200
    finally:
        await _cleanup_org(session_factory, org_name)
