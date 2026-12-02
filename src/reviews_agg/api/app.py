"""FastAPI application factory, middleware, lifespan, and unified error handlers."""

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from reviews_agg.api.dependencies import SyncTaskStore, verify_api_key
from reviews_agg.api.routers import analytics, health, locations, reviews, sync
from reviews_agg.api.sync_guard import SyncConcurrencyGuard, SyncConflictError
from reviews_agg.config import settings
from reviews_agg.db.session import engine
from reviews_agg.providers.base import (
    CaptchaRequiredError,
    InvalidUrlError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    UrlResolutionError,
)

OPENAPI_TAGS = [
    {
        "name": "Health",
        "description": (
            "Service readiness, PostgreSQL ping, Alembic revision, and sanitized doctor checks."
        ),
    },
    {
        "name": "Reviews",
        "description": (
            "Universal review filtering, slice aggregations, boolean DSL search (AND/OR/NOT), "
            "streaming CSV/JSONL/XLSX/JSON exports, and review change history."
        ),
    },
    {
        "name": "Organizations & Locations",
        "description": (
            "Manage organizations, discover sibling 2GIS branches, register locations, "
            "attach map sources, and check GEO_MISMATCH warnings."
        ),
    },
    {
        "name": "Sync",
        "description": (
            "Trigger single-location or organization-wide synchronization (sync or background), "
            "poll background tasks, and inspect sync_runs history."
        ),
    },
    {
        "name": "Analytics",
        "description": (
            "Location insights, time-series trends, provider/branch benchmarks, rating change "
            "audits, attention queues, keyword sentiment, and custom pivot table constructor."
        ),
    },
]


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    if not hasattr(app.state, "sync_task_store"):
        app.state.sync_task_store = SyncTaskStore()
    if not hasattr(app.state, "sync_guard"):
        app.state.sync_guard = SyncConcurrencyGuard()
    try:
        yield
    finally:
        await engine.dispose()


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(SyncConflictError)
    async def handle_sync_conflict(_request: Request, exc: SyncConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error_code": "SYNC_IN_PROGRESS",
                "detail": exc.detail,
                "active_task_id": exc.active_task_id,
            },
        )

    @app.exception_handler(ValueError)
    async def handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        msg = str(exc) or "Invalid request parameter."
        is_not_found = "not found" in msg.lower()
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND if is_not_found else status.HTTP_400_BAD_REQUEST,
            content={
                "error_code": "NOT_FOUND" if is_not_found else "BAD_REQUEST",
                "detail": msg,
            },
        )

    @app.exception_handler(InvalidUrlError)
    @app.exception_handler(UrlResolutionError)
    async def handle_url_error(_request: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error_code": exc.code, "detail": exc.message},
        )

    @app.exception_handler(CaptchaRequiredError)
    async def handle_captcha_error(_request: Request, exc: CaptchaRequiredError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error_code": exc.code, "detail": exc.message},
        )

    @app.exception_handler(RateLimitError)
    async def handle_rate_limit_error(_request: Request, exc: RateLimitError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error_code": exc.code, "detail": exc.message},
        )

    @app.exception_handler(ProviderTimeoutError)
    async def handle_timeout_error(_request: Request, exc: ProviderTimeoutError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            content={"error_code": exc.code, "detail": exc.message},
        )

    @app.exception_handler(ProviderError)
    async def handle_provider_error(_request: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"error_code": exc.code, "detail": exc.message},
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        error_code = (
            "UNAUTHORIZED"
            if exc.status_code == status.HTTP_401_UNAUTHORIZED
            else f"HTTP_{exc.status_code}"
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error_code": error_code,
                "detail": exc.detail,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error_code": "VALIDATION_ERROR",
                "detail": jsonable_encoder(exc.errors()),
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error_code": "INTERNAL_SERVER_ERROR",
                "detail": "An internal server error occurred.",
            },
        )


def _parse_cors_origins(raw_origins: str) -> list[str]:
    origins = [item.strip() for item in raw_origins.split(",") if item.strip()]
    return origins or ["*"]


def _contains_nul_in_json(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(_contains_nul_in_json(item) for item in value)
    if isinstance(value, dict):
        return any(
            (isinstance(k, str) and "\x00" in k) or _contains_nul_in_json(v)
            for k, v in value.items()
        )
    return False


async def _request_has_nul_byte(request: Request) -> bool:
    if "\x00" in request.url.path:
        return True
    if any("\x00" in k or "\x00" in v for k, v in request.query_params.multi_items()):
        return True
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        body = await request.body()
        if b"\x00" in body or b"\\u0000" in body.lower():
            try:
                parsed = json.loads(body)
            except ValueError:
                return b"\x00" in body
            return _contains_nul_in_json(parsed)
    return False


def create_app() -> FastAPI:
    """Create and configure the Geo Reviews Aggregator FastAPI application."""
    application = FastAPI(
        title="Geo Reviews Aggregator API",
        description=(
            "Production REST API for aggregating, filtering, searching, analyzing, and "
            "exporting customer reviews across 2GIS, Google Maps, and Yandex Maps."
        ),
        version="1.0.0",
        openapi_tags=OPENAPI_TAGS,
        lifespan=_lifespan,
    )
    application.state.sync_task_store = SyncTaskStore()
    application.state.sync_guard = SyncConcurrencyGuard()

    cors_origins = _parse_cors_origins(settings.API_CORS_ORIGINS)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def reject_nul_bytes(request: Request, call_next):  # type: ignore[no-untyped-def]
        if await _request_has_nul_byte(request):
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error_code": "VALIDATION_ERROR",
                    "detail": "NUL byte (\\x00) is not allowed in request parameters or body.",
                },
            )
        return await call_next(request)

    @application.middleware("http")
    async def add_process_time_header(request: Request, call_next):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
        return response

    _register_exception_handlers(application)

    api_v1_deps = [Depends(verify_api_key)]
    application.include_router(health.router)
    application.include_router(reviews.router, dependencies=api_v1_deps)
    application.include_router(locations.router, dependencies=api_v1_deps)
    application.include_router(sync.router, dependencies=api_v1_deps)
    application.include_router(analytics.router, dependencies=api_v1_deps)

    return application


app = create_app()
