"""Tracer selection from settings: the only place that decides whether Langfuse is used.

Tracing never prevents the application from starting: disabled, incomplete or broken
configuration all yield the no-op tracer (with a warning in the last two cases).
"""

import logging

from app.core.config import Settings
from app.observability.base import NOOP_TRACER, Tracer

logger = logging.getLogger(__name__)


def build_tracer(settings: Settings) -> Tracer:
    if not settings.langfuse_enabled:
        return NOOP_TRACER
    if (
        settings.langfuse_base_url is None
        or settings.langfuse_public_key is None
        or settings.langfuse_secret_key is None
    ):
        logger.warning(
            "observability_disabled",
            extra={"backend": "langfuse", "reason": "incomplete_configuration"},
        )
        return NOOP_TRACER
    try:
        from app.observability.langfuse_tracer import LangfuseTracer

        return LangfuseTracer(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            base_url=settings.langfuse_base_url,
            environment=settings.app_env,
            release=settings.app_version,
            timeout_seconds=settings.langfuse_timeout_seconds,
            sample_rate=settings.langfuse_sample_rate,
        )
    except Exception as exc:
        logger.warning(
            "observability_disabled",
            extra={
                "backend": "langfuse",
                "reason": "client_error",
                "error_type": type(exc).__name__,
            },
        )
        return NOOP_TRACER
