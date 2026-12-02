"""Application configuration loaded from environment variables."""

from typing import Any, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings backed by environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/reviews_agg"
    GEO_MISMATCH_THRESHOLD_METERS: float = 400.0
    DEFAULT_REQUEST_TIMEOUT_SEC: float = 30.0
    TWOGIS_API_KEY: str | None = None
    TWOGIS_CATALOG_API_KEY: str | None = None
    YANDEX_CAPTCHA_MODE: Literal["interactive", "solver", "fail"] = "interactive"
    YANDEX_PLAYWRIGHT_PROFILE_DIR: str = ".playwright_profile/yandex"
    YANDEX_USE_PERSISTENT_PROFILE: bool = True
    YANDEX_PLAYWRIGHT_CHANNEL: str | None = None
    CAPTCHA_SOLVER_API_KEY: str | None = None
    PLAYWRIGHT_HEADLESS: bool = True
    GOOGLE_MAPS_LOCALE: str = "ru"
    GOOGLE_PLAYWRIGHT_PROFILE_DIR: str = ".playwright_profile/google"
    GOOGLE_USE_PERSISTENT_PROFILE: bool = True
    GOOGLE_PLAYWRIGHT_CHANNEL: str | None = None
    LOG_LEVEL: str = "INFO"
    API_KEY: str | None = None
    API_CORS_ORIGINS: str = "*"

    @field_validator(
        "TWOGIS_API_KEY",
        "TWOGIS_CATALOG_API_KEY",
        "CAPTCHA_SOLVER_API_KEY",
        "YANDEX_PLAYWRIGHT_CHANNEL",
        "GOOGLE_PLAYWRIGHT_CHANNEL",
        "API_KEY",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, value: Any) -> Any:
        """Convert blank environment string values to None for optional fields."""
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


settings = Settings()
