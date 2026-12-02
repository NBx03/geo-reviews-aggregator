"""FastAPI application factory, middleware, lifespan, and unified error handlers."""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from reviews_agg.api.dependencies import SyncTaskStore
from reviews_agg.api.routers import analytics, health, locations, reviews, sync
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
            "CSV/XLSX/JSON exports, and review change history."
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
    try:
        yield
    finally:
        await engine.dispose()


def _register_exception_handlers(app: FastAPI) -> None:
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
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error_code": f"HTTP_{exc.status_code}",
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

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def add_process_time_header(request: Request, call_next):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
        return response

    _register_exception_handlers(application)

    application.include_router(health.router)
    application.include_router(reviews.router)
    application.include_router(locations.router)
    application.include_router(sync.router)
    application.include_router(analytics.router)

    return application


app = create_app()
