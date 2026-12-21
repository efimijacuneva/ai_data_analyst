"""FastAPI application factory.

Run with: ``uvicorn app.main:create_app --factory``. A factory (instead of a
module-level app) means importing this module has no side effects, and tests can
build isolated apps with their own settings and database.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_v1_router
from app.api.routes import health
from app.api.routes.datasets import UPLOAD_PATH
from app.core.config import Settings, get_settings
from app.core.counters import (
    CounterStore,
    build_counter_store,
    for_rate_limits,
    for_usage_limits,
)
from app.core.errors import register_exception_handlers
from app.core.isolation import start_fork_server
from app.core.logging import configure_logging
from app.core.middleware import (
    REQUEST_ID_HEADER,
    BodySizeLimitMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.rate_limit import RateLimiter
from app.db.database import Database
from app.schemas.errors import ErrorResponse
from app.services.jobs import JobQueue
from app.services.llm_usage import LLMUsageLimiter
from app.services.ml.tracking import ExperimentTracker, build_tracker
from app.services.storage.base import ObjectStorage
from app.services.storage.s3 import S3ObjectStorage
from app.workers.celery_app import build_celery_app
from app.workers.queue import CeleryJobQueue

logger = logging.getLogger(__name__)

# JSON bodies are small; only the upload endpoint accepts large bodies. Multipart
# framing (boundaries, part headers, form fields) needs a little headroom.
DEFAULT_BODY_LIMIT_BYTES = 1024 * 1024
MULTIPART_OVERHEAD_BYTES = 64 * 1024

API_DESCRIPTION = """
Upload tabular datasets, ask questions in natural language, and receive answers
computed deterministically from the data.

**Authentication:** register, then log in to obtain a JWT and send it as
`Authorization: Bearer <token>` (use the *Authorize* button on this page).

**Errors** always use the shape `{"error": {"code", "message", "request_id", "details"}}`.
Every response carries an `X-Request-ID` header; quote it when reporting a problem.
"""


def create_app(
    settings: Settings | None = None,
    database: Database | None = None,
    storage: ObjectStorage | None = None,
    ml_tracker: ExperimentTracker | None = None,
    job_queue: JobQueue | None = None,
    counters: CounterStore | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    db = database or Database.from_settings(settings)
    object_storage = storage or S3ObjectStorage.from_settings(settings)
    # One MLflow client per process; creating it makes no network call. Unset
    # MLFLOW_TRACKING_URI = ML endpoints answer 503 ML_TRACKING_NOT_CONFIGURED.
    if ml_tracker is None:
        ml_tracker = build_tracker(settings)
    # Background jobs: the API only publishes (job id only); workflows, LLM calls and
    # tracing run in the worker (app/workers), so the API needs no LLM key. Creating the
    # Celery app makes no network call; without CELERY_BROKER_URL, submission answers 503.
    if job_queue is None and settings.celery_broker_url is not None:
        job_queue = CeleryJobQueue(build_celery_app(settings))
    # Rate limits and the LLM usage limit share the broker's Redis (no network call here).
    counter_store = counters if counters is not None else build_counter_store(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if "process" in (settings.ml_isolation, settings.data_isolation):
            start_fork_server()  # before any request: heavy steps never wait for it
        logger.info(
            "application_startup",
            extra={
                "environment": settings.app_env,
                "version": settings.app_version,
                "ml_tracking": "mlflow" if ml_tracker is not None else "disabled",
                "job_queue": "celery" if job_queue is not None else "disabled",
            },
        )
        yield
        db.dispose()
        logger.info("application_shutdown")

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=API_DESCRIPTION,
        lifespan=lifespan,
        responses={500: {"model": ErrorResponse, "description": "Unexpected server error."}},
        # Off in production unless API_DOCS_ENABLED=true (Settings.docs_enabled).
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    app.state.database = db
    app.state.storage = object_storage
    app.state.ml_tracker = ml_tracker
    app.state.job_queue = job_queue
    app.state.rate_limiter = RateLimiter(
        for_rate_limits(counter_store), enabled=settings.rate_limit_enabled
    )
    app.state.llm_usage = LLMUsageLimiter(
        for_usage_limits(counter_store), settings.llm_daily_call_limit_per_user
    )

    register_exception_handlers(app)

    # Middleware added last runs first: request context wraps everything, CORS included.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.api_cors_origins,
        allow_credentials=False,  # auth uses bearer tokens, not cookies
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER],
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        default_limit=DEFAULT_BODY_LIMIT_BYTES,
        path_limits={UPLOAD_PATH: settings.max_upload_bytes + MULTIPART_OVERHEAD_BYTES},
        path_error_codes={UPLOAD_PATH: "FILE_TOO_LARGE"},
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)

    app.include_router(health.router)
    app.include_router(api_v1_router)
    return app
