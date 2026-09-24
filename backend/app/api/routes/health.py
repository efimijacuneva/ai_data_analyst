"""Liveness and readiness probes (unversioned, unauthenticated)."""

import logging

from fastapi import APIRouter
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import DatabaseDep, SettingsDep
from app.core.errors import ServiceUnavailableError
from app.schemas.errors import ErrorResponse
from app.schemas.health import HealthResponse, ReadinessResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    summary="Liveness probe",
    description="Returns 200 while the process is running. Performs no dependency checks.",
)
def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(status="ok", version=settings.app_version)


@router.get(
    "/ready",
    summary="Readiness probe",
    description="Returns 200 when the service can handle traffic (database reachable), "
    "otherwise 503 with the failing checks.",
    responses={503: {"model": ErrorResponse, "description": "A dependency is unavailable."}},
)
def ready(database: DatabaseDep) -> ReadinessResponse:
    try:
        database.ping()
    except SQLAlchemyError as exc:
        # Log the exception type only: driver messages can contain host/user details.
        logger.warning(
            "readiness_check_failed",
            extra={"check": "database", "error_type": type(exc).__name__},
        )
        raise ServiceUnavailableError(
            "Service is not ready.", details={"checks": {"database": "unavailable"}}
        ) from exc
    return ReadinessResponse(status="ready", checks={"database": "ok"})
