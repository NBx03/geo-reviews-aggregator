"""Stub provider for Yandex Maps reviews."""

from datetime import datetime

from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import BaseReviewProvider, ProviderError
from reviews_agg.schemas.domain import ProviderFetchResult


class YandexMapsProvider(BaseReviewProvider):
    """Placeholder Yandex Maps provider until full implementation."""

    provider = ProviderType.YANDEX

    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Raise NOT_IMPLEMENTED error."""
        raise ProviderError(
            "Yandex Maps provider is not implemented yet",
            code="NOT_IMPLEMENTED",
        )
