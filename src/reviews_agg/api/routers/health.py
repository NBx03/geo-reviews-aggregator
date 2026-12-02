"""Health check and environment diagnostics endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from reviews_agg.api.dependencies import get_query_service, verify_api_key
from reviews_agg.schemas.api import DoctorResponse, HealthResponse
from reviews_agg.services.query_service import ReviewQueryService

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Service & database health check",
    description=(
        "Check PostgreSQL connectivity and active Alembic revision without leaking secrets."
    ),
)
async def health_check(
    response: Response,
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> HealthResponse:
    result = await query_service.check_health()
    if result.database != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result


@router.get(
    "/api/v1/health/doctor",
    response_model=DoctorResponse,
    dependencies=[Depends(verify_api_key)],
    summary="Environment & provider diagnostics",
    description=(
        "Return sanitized diagnostics for PostgreSQL, Alembic, entity counts, "
        "2GIS API key configuration, Google auth cookies, and Yandex profile readiness."
    ),
)
async def doctor_check(
    query_service: Annotated[ReviewQueryService, Depends(get_query_service)],
) -> DoctorResponse:
    return await query_service.get_doctor_status()
