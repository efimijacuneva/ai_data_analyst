"""Liveness and readiness probes (unversioned, unauthenticated)."""

import logging

from fastapi import APIRouter
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import DatabaseDep, SettingsDep, StorageDep
from app.core.errors import ServiceUnavailableError
from app.schemas.errors import ErrorResponse
from app.schemas.health import HealthResponse, ReadinessResponse
from app.services.storage.base import StorageUnavailableError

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
    description="Returns 200 when the service can handle traffic (database and object storage "
    "reachable), otherwise 503 with the status of every check.",
    responses={503: {"model": ErrorResponse, "description": "A dependency is unavailable."}},
)
def ready(database: DatabaseDep, storage: StorageDep) -> ReadinessResponse:
    checks: dict[str, str] = {}
    try:
        database.ping()
        checks["database"] = "ok"
    except SQLAlchemyError as exc:
        # Log the exception type only: driver messages can contain host/user details.
        logger.warning(
            "readiness_check_failed", extra={"check": "database", "error_type": type(exc).__name__}
        )
        checks["database"] = "unavailable"
    try:
        storage.check()
        checks["storage"] = "ok"
    except StorageUnavailableError:
        checks["storage"] = "unavailable"  # details already logged by the storage layer

    if any(value != "ok" for value in checks.values()):
        raise ServiceUnavailableError("Service is not ready.", details={"checks": checks})
    return ReadinessResponse(status="ready", checks=dict.fromkeys(checks, "ok"))
