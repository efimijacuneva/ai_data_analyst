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

from app.agents.demo import demo_responder
from app.api.router import api_v1_router
from app.api.routes import health
from app.api.routes.datasets import UPLOAD_PATH
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import (
    REQUEST_ID_HEADER,
    BodySizeLimitMiddleware,
    RequestContextMiddleware,
)
from app.db.database import Database
from app.llm.base import LLMProvider
from app.llm.factory import build_llm_provider
from app.observability.base import Tracer
from app.observability.factory import build_tracer
from app.schemas.errors import ErrorResponse
from app.services.ml.tracking import ExperimentTracker, build_tracker
from app.services.storage.base import ObjectStorage
from app.services.storage.s3 import S3ObjectStorage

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
    llm_provider: LLMProvider | None = None,
    ml_tracker: ExperimentTracker | None = None,
    tracer: Tracer | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    db = database or Database.from_settings(settings)
    object_storage = storage or S3ObjectStorage.from_settings(settings)
    # One provider (and HTTP connection pool) per process. Building it makes no network
    # call; the fake provider needs no key, so a key-less start always works.
    if llm_provider is None and settings.agent_planner == "llm":
        llm_provider = build_llm_provider(settings, fake_responder=demo_responder)
    # One MLflow client per process; creating it makes no network call. Unset
    # MLFLOW_TRACKING_URI = ML endpoints answer 503 ML_TRACKING_NOT_CONFIGURED.
    if ml_tracker is None:
        ml_tracker = build_tracker(settings)
    # LLM/agent tracing (Langfuse, Phase 8): no-op unless enabled and configured; never
    # a reason for the application to fail to start.
    workflow_tracer = tracer or build_tracer(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "application_startup",
            extra={
                "environment": settings.app_env,
                "version": settings.app_version,
                "agent_planner": settings.agent_planner,
                "llm_provider": llm_provider.name if llm_provider else None,
                "llm_model": llm_provider.model if llm_provider else None,
                "ml_tracking": "mlflow" if ml_tracker is not None else "disabled",
                "observability": workflow_tracer.name,
            },
        )
        yield
        try:
            workflow_tracer.shutdown()  # flushes queued spans (bounded by its timeout)
        except Exception as exc:  # observability must never break shutdown either
            logger.warning(
                "observability_error",
                extra={"operation": "shutdown", "error_type": type(exc).__name__},
            )
        db.dispose()
        logger.info("application_shutdown")

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=API_DESCRIPTION,
        lifespan=lifespan,
        responses={500: {"model": ErrorResponse, "description": "Unexpected server error."}},
    )
    app.state.settings = settings
    app.state.database = db
    app.state.storage = object_storage
    app.state.llm_provider = llm_provider
    app.state.ml_tracker = ml_tracker
    app.state.tracer = workflow_tracer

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
    app.add_middleware(RequestContextMiddleware)

    app.include_router(health.router)
    app.include_router(api_v1_router)
    return app
