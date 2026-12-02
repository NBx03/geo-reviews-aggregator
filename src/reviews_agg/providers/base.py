"""Base provider contract, URL resolution DTO, and provider error hierarchy."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime

from pydantic import BaseModel

from reviews_agg.db.models import ProviderType
from reviews_agg.schemas.domain import NormalizedReview, NormalizedSummary, ProviderFetchResult


class ProviderError(Exception):
    """Base exception for review provider and URL resolution errors."""

    default_code: str = "PROVIDER_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        self.code = code or self.default_code
        self.message = message
        super().__init__(message)


class InvalidUrlError(ProviderError):
    """Raised when a URL does not match any supported map provider or lacks a place ID."""

    default_code = "INVALID_URL"


class UrlResolutionError(ProviderError):
    """Raised when expanding a shortened map URL fails due to network or HTTP errors."""

    default_code = "URL_RESOLUTION_FAILED"


class RateLimitError(ProviderError):
    """Raised when a provider rejects requests due to rate limiting."""

    default_code = "RATE_LIMIT"


class CaptchaRequiredError(ProviderError):
    """Raised when a provider requires solving a CAPTCHA challenge."""

    default_code = "CAPTCHA_REQUIRED"


class ProviderTimeoutError(ProviderError):
    """Raised when a provider request or browser operation times out."""

    default_code = "TIMEOUT"


class ProviderParseError(ProviderError):
    """Raised when a provider response cannot be parsed into expected structures."""

    default_code = "PARSE_ERROR"


class ResolvedLocationUrl(BaseModel):
    """Normalized provider identity and optional coordinates parsed from a map URL."""

    provider: ProviderType
    raw_url: str
    canonical_url: str
    external_place_id: str
    latitude: float | None = None
    longitude: float | None = None


class ReviewPage(BaseModel):
    """Single page of normalized reviews emitted by a streaming provider."""

    reviews: list[NormalizedReview]
    offset: int
    next_offset: int
    has_more: bool
    summary: NormalizedSummary | None = None
    reached_since_cutoff: bool = False
    next_cursor: str | None = None
    limited_view: bool = False
    source_capped: bool = False
    source_cap_reason: str | None = None


class BaseReviewProvider(ABC):
    """Abstract contract implemented by every map platform provider."""

    provider: ProviderType
    supports_streaming: bool = False

    @abstractmethod
    async def fetch(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> ProviderFetchResult:
        """Fetch location summary and reviews from the provider."""

    def iter_pages(
        self,
        external_place_id: str,
        canonical_url: str,
        *,
        start_offset: int = 0,
        start_cursor: str | None = None,
        since_dt: datetime | None = None,
        max_reviews: int | None = None,
    ) -> AsyncIterator[ReviewPage]:
        """Yield review pages sequentially for resumable synchronization."""
        raise NotImplementedError(
            f"{self.__class__.__name__} does not support streaming pagination."
        )
