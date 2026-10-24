"""Structured logging with request/analysis context and secret redaction.

Every log line carries the current context (request_id, user_id, dataset_id,
analysis_id, job_id, step) taken from contextvars, so API and worker logs can be
correlated. Values under sensitive-looking keys are masked before output.
"""

import json
import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app.core.config import LogFormat, LogLevel

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
user_id_var: ContextVar[str | None] = ContextVar("user_id", default=None)
dataset_id_var: ContextVar[str | None] = ContextVar("dataset_id", default=None)
analysis_id_var: ContextVar[str | None] = ContextVar("analysis_id", default=None)
job_id_var: ContextVar[str | None] = ContextVar("job_id", default=None)
step_var: ContextVar[str | None] = ContextVar("step", default=None)

_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "user_id": user_id_var,
    "dataset_id": dataset_id_var,
    "analysis_id": analysis_id_var,
    "job_id": job_id_var,
    "step": step_var,
}

REDACTED = "[REDACTED]"
_SENSITIVE_KEY_PARTS = (
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "access_key",
    "database_url",
    "private_key",
)

# Attributes every LogRecord has; anything else was passed via `extra=`.
_STANDARD_RECORD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys()
) | {"message", "asctime"}

# PostgreSQL appends "DETAIL: Failing row contains (...)" / "Key (email)=(...)" to
# constraint errors. Those are row values (emails, hashes, dataset cells), so they
# are scrubbed from every formatted traceback.
_DB_DETAIL_LINE = re.compile(r"^(\s*DETAIL:).*$", flags=re.MULTILINE)

# Marks handlers installed by configure_logging so reconfiguring replaces only ours.
_HANDLER_MARKER = "_ai_data_analyst_handler"
_configured: tuple[LogLevel, LogFormat] | None = None


def is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def redact(value: Any) -> Any:
    """Recursively mask values stored under sensitive-looking keys."""
    if isinstance(value, Mapping):
        return {
            key: REDACTED if is_sensitive_key(str(key)) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


@contextmanager
def bind_context(**values: str | None) -> Iterator[None]:
    """Temporarily bind log context, e.g. ``with bind_context(analysis_id=...)``."""
    unknown = set(values) - _CONTEXT_VARS.keys()
    if unknown:
        raise ValueError(f"Unknown log context keys: {sorted(unknown)}")
    tokens = [(_CONTEXT_VARS[key], _CONTEXT_VARS[key].set(val)) for key, val in values.items()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def current_context() -> dict[str, str]:
    """The bound log context, to carry it into a child process (app/core/isolation.py)."""
    return {key: value for key, var in _CONTEXT_VARS.items() if (value := var.get()) is not None}


def scrub_exception_text(text: str) -> str:
    return _DB_DETAIL_LINE.sub(rf"\1 {REDACTED}", text)


def _record_fields(record: logging.LogRecord) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, var in _CONTEXT_VARS.items():
        value = var.get()
        if value is not None:
            fields[key] = value
    for key, value in record.__dict__.items():
        if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_"):
            fields[key] = value
    return redact(fields)  # type: ignore[no-any-return]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **_record_fields(record),
        }
        if record.exc_info:
            payload["exception"] = scrub_exception_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%H:%M:%S")
        fields = " ".join(f"{key}={value}" for key, value in _record_fields(record).items())
        line = f"{timestamp} {record.levelname:<8} {record.name}: {record.getMessage()}"
        if fields:
            line = f"{line} | {fields}"
        if record.exc_info:
            exception = scrub_exception_text(self.formatException(record.exc_info))
            line = f"{line}\n{exception}"
        return line


QUIET_LOGGERS = (
    "anthropic",
    "openai",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    # Langfuse SDK and its OpenTelemetry exporter log span payloads at DEBUG.
    "langfuse",
    "opentelemetry",
    # Celery/kombu attach task arguments and broker details to their INFO records; the
    # job runner logs the safe lifecycle events (job_started, job_finished) instead.
    "celery",
    "kombu",
    "amqp",
)


def logging_setup() -> tuple[LogLevel, LogFormat] | None:
    """The last configure_logging() arguments (child processes log the same way)."""
    return _configured


def configure_logging(level: LogLevel, fmt: LogFormat) -> None:
    """Route all logging (including uvicorn's) to stdout in the chosen format."""
    global _configured
    _configured = (level, fmt)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else ConsoleFormatter())
    setattr(handler, _HANDLER_MARKER, True)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARKER, False):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)

    # Uvicorn installs its own handlers; send its records through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    # LLM SDKs and their HTTP clients log request details (URLs, options, headers) at
    # DEBUG/INFO. Pinned to WARNING whatever LOG_LEVEL is: prompts, completions and
    # API keys never reach the logs through them.
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
