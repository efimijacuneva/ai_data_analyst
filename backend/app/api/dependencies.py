"""FastAPI dependencies shared by route modules."""

from collections.abc import Callable, Iterator
from typing import Annotated, Any, cast

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.core.rate_limit import (
    HOUR,
    MINUTE,
    Limit,
    LoginThrottle,
    RateLimiter,
    client_address,
)
from app.core.security import PasswordHasher, get_password_hasher
from app.db.database import Database
from app.db.models.user import User
from app.services.analysis.service import AnalysisEngine
from app.services.auth import AuthService
from app.services.datasets import DatasetService
from app.services.jobs import JobQueue, JobService
from app.services.llm_usage import LLMUsageLimiter
from app.services.ml.service import MLService
from app.services.ml.tracking import ExperimentTracker
from app.services.storage.base import ObjectStorage


def get_app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_database(request: Request) -> Database:
    return cast(Database, request.app.state.database)


def get_storage(request: Request) -> ObjectStorage:
    return cast(ObjectStorage, request.app.state.storage)


def get_ml_tracker(request: Request) -> ExperimentTracker | None:
    return cast(ExperimentTracker | None, request.app.state.ml_tracker)


def get_job_queue(request: Request) -> JobQueue | None:
    return cast(JobQueue | None, request.app.state.job_queue)


def get_rate_limiter(request: Request) -> RateLimiter:
    return cast(RateLimiter, request.app.state.rate_limiter)


def get_llm_usage(request: Request) -> LLMUsageLimiter:
    return cast(LLMUsageLimiter, request.app.state.llm_usage)


def get_db_session(database: Annotated[Database, Depends(get_database)]) -> Iterator[Session]:
    with database.session() as session:
        yield session


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
DatabaseDep = Annotated[Database, Depends(get_database)]
DbSessionDep = Annotated[Session, Depends(get_db_session)]
StorageDep = Annotated[ObjectStorage, Depends(get_storage)]
RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]
LLMUsageDep = Annotated[LLMUsageLimiter, Depends(get_llm_usage)]


def get_client_address(request: Request, settings: SettingsDep) -> str:
    """The client's address (X-Forwarded-For only from API_TRUSTED_PROXIES)."""
    peer = request.client.host if request.client else None
    forwarded = request.headers.get("x-forwarded-for")
    return client_address(peer, forwarded, settings.trusted_proxy_networks)


ClientAddressDep = Annotated[str, Depends(get_client_address)]


def get_login_throttle(limiter: RateLimiterDep, settings: SettingsDep) -> LoginThrottle:
    return LoginThrottle(limiter, settings)


LoginThrottleDep = Annotated[LoginThrottle, Depends(get_login_throttle)]


def limit_registrations(
    address: ClientAddressDep, limiter: RateLimiterDep, settings: SettingsDep
) -> None:
    limiter.hit(Limit("register", settings.register_max_per_ip_per_hour, HOUR), address)


def get_auth_service(
    session: DbSessionDep,
    settings: SettingsDep,
    hasher: Annotated[PasswordHasher, Depends(get_password_hasher)],
) -> AuthService:
    return AuthService(session, settings, hasher)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]

# auto_error=False: missing credentials produce our standard 401 error body.
bearer_scheme = HTTPBearer(
    auto_error=False,
    description="Access token from `POST /api/v1/auth/login`.",
)


def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    auth: AuthServiceDep,
) -> User:
    """Authenticated, active user for this request; 401/403 otherwise."""
    if credentials is None:
        raise UnauthorizedError()
    user = auth.get_user_for_token(credentials.credentials)
    # Picked up by RequestContextMiddleware for the access log line.
    request.state.user_id = str(user.id)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_dataset_service(
    session: DbSessionDep, storage: StorageDep, settings: SettingsDep
) -> DatasetService:
    return DatasetService(session, storage, settings)


DatasetServiceDep = Annotated[DatasetService, Depends(get_dataset_service)]


def get_analysis_engine(
    session: DbSessionDep, storage: StorageDep, settings: SettingsDep
) -> AnalysisEngine:
    return AnalysisEngine(session, storage, settings)


AnalysisEngineDep = Annotated[AnalysisEngine, Depends(get_analysis_engine)]
MLTrackerDep = Annotated[ExperimentTracker | None, Depends(get_ml_tracker)]


def get_ml_service(
    session: DbSessionDep, storage: StorageDep, settings: SettingsDep, tracker: MLTrackerDep
) -> MLService:
    return MLService(session, storage, settings, tracker=tracker)


MLServiceDep = Annotated[MLService, Depends(get_ml_service)]


JobQueueDep = Annotated[JobQueue | None, Depends(get_job_queue)]


def get_job_service(
    session: DbSessionDep,
    storage: StorageDep,
    settings: SettingsDep,
    queue: JobQueueDep,
    tracker: MLTrackerDep,
    llm_usage: LLMUsageDep,
) -> JobService:
    ml_available = settings.agent_planner == "llm" and tracker is not None
    return JobService(
        session, storage, settings, queue, ml_available=ml_available, llm_usage=llm_usage
    )


# --- per-user request budgets (docs/security.md, "Rate limits and quotas") -----------------


def _per_user_limit(name: str, window_seconds: int, setting: Callable[[Settings], int]) -> Any:
    """A route dependency that charges one request to the authenticated user."""

    def dependency(user: CurrentUser, limiter: RateLimiterDep, settings: SettingsDep) -> None:
        limiter.hit(Limit(name, setting(settings), window_seconds), str(user.id))

    return Depends(dependency)


UploadRateLimit = _per_user_limit("upload", HOUR, lambda s: s.upload_max_per_user_per_hour)
JobSubmitRateLimit = _per_user_limit(
    "job-submit", MINUTE, lambda s: s.job_submit_max_per_user_per_minute
)
QueryRateLimit = _per_user_limit("query", MINUTE, lambda s: s.query_max_per_user_per_minute)
TrainingRateLimit = _per_user_limit("training", HOUR, lambda s: s.training_max_per_user_per_hour)
PredictionRateLimit = _per_user_limit(
    "prediction", MINUTE, lambda s: s.prediction_max_per_user_per_minute
)
RegistrationRateLimit = Depends(limit_registrations)
# List endpoints: a larger offset only produces an empty page; an unbounded one (> 2^63)
# overflowed the database's integer and surfaced as a 500.
MAX_LIST_OFFSET = 1_000_000


JobServiceDep = Annotated[JobService, Depends(get_job_service)]
