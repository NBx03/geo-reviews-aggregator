"""Stub provider for Google Maps reviews."""

from datetime import datetime

from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import BaseReviewProvider, ProviderError
from reviews_agg.schemas.domain import ProviderFetchResult


class GoogleMapsProvider(BaseReviewProvider):
    """Placeholder Google Maps provider until full implementation."""

    provider = ProviderType.GOOGLE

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
            "Google Maps provider is not implemented yet",
            code="NOT_IMPLEMENTED",
        )
