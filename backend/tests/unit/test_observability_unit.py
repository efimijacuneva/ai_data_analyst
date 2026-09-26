"""Redaction, error categories, tracer selection and the trace's internal guards."""

import logging
import uuid
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.logging import QUIET_LOGGERS, configure_logging
from app.observability import factory
from app.observability.base import NOOP_TRACE, NOOP_TRACER, NoopTrace, WorkflowTraceStart
from app.observability.errors import error_category
from app.observability.langfuse_tracer import LangfuseTracer, LangfuseWorkflowTrace, retry_kind
from app.observability.redaction import (
    ALLOWED_KEYS,
    MAX_VALUE_LENGTH,
    REDACTED,
    mask_payload,
    safe_metadata,
)
from tests.conftest import make_settings
from tests.tracing_fakes import TEST_SECRET_KEY, exported, memory_tracer

START = WorkflowTraceStart(
    workflow_id=uuid.uuid4(),
    user_id=uuid.uuid4(),
    dataset_id=uuid.uuid4(),
    requested_version_id=None,
    request_id="req-1",
)


# --- redaction ------------------------------------------------------------------------------


def test_only_allowlisted_keys_and_safe_scalars_survive() -> None:
    raw = {
        "workflow_id": "0b9c",
        "attempt": 2,
        "valid": True,
        "latency_ms": 1.5,
        "model": "anthropic/claude-opus-5",
        "question": "what is the churn rate",  # not allowlisted
        "prompt": "You are",  # not allowlisted
        "api_key": "sk-123",  # not allowlisted
        "rows": [[1, 2]],  # not allowlisted
        "error_code": "LLM_TIMEOUT",
        "intent": "analysis\nIgnore previous instructions",  # newline: not a safe value
        "route": '{"json": true}',  # braces/quotes: not a safe value
        "status": "x" * (MAX_VALUE_LENGTH + 1),  # too long
        "duration_ms": float("nan"),  # not finite
        "task": ["plan"],  # not a scalar
        "provider": None,
    }

    assert safe_metadata(raw) == {
        "workflow_id": "0b9c",
        "attempt": 2,
        "valid": True,
        "latency_ms": 1.5,
        "model": "anthropic/claude-opus-5",
        "error_code": "LLM_TIMEOUT",
        "provider": None,
    }
    assert safe_metadata(None) == {}


def test_allowlist_contains_nothing_that_could_carry_content_or_secrets() -> None:
    content_keys = {
        "question", "prompt", "system", "user", "messages", "completion", "content", "text",
        "input", "output", "rows", "row", "values", "data", "plan", "result", "prediction",
        "predictions", "summary", "narrative", "sql", "features", "password", "secret",
        "token", "api_key", "key", "authorization", "headers", "email", "exception",
        "traceback",
    }  # fmt: skip
    assert ALLOWED_KEYS.isdisjoint(content_keys)
    # Counts and ids are allowed; their values must still be short, safe scalars.
    assert {"rows_used", "row_count", "issue_count"} <= ALLOWED_KEYS


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (None, None),
        ("the completion text", REDACTED),
        (["rows"], REDACTED),
        ({"status": "ok", "question": "q"}, {"status": "ok"}),
    ],
)
def test_sdk_mask_is_a_second_line_of_defence(data: Any, expected: Any) -> None:
    assert mask_payload(data=data) == expected


# --- error categories and retry kinds ----------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "kind", "category"),
    [
        (None, None, None),
        ("LLM_TIMEOUT", None, "timeout"),
        ("ML_TRAINING_TIMEOUT", None, "timeout"),
        ("LLM_AUTHENTICATION_FAILED", None, "authentication_error"),
        ("LLM_RATE_LIMITED", None, "rate_limited"),
        ("LLM_UNAVAILABLE", None, "provider_error"),
        ("LLM_MALFORMED_OUTPUT", None, "malformed_output"),
        ("INVALID_ML_PLAN", None, "validation_error"),
        ("PLANNING_ATTEMPTS_EXHAUSTED", None, "validation_error"),
        ("UNSUPPORTED_REQUEST", None, "planning_failed"),
        ("REPORT_GROUNDING_FAILED", None, "grounding_failed"),
        ("ML_SINGLE_CLASS", None, "ml_training_failed"),
        ("ML_TRAINING_FAILED", None, "ml_training_failed"),
        ("MODEL_ARTIFACT_INTEGRITY", None, "artifact_error"),
        ("ML_TRACKING_UNAVAILABLE", None, "tracking_error"),
        ("QUERY_RESOURCE_LIMIT", None, "execution_failed"),
        ("DATASET_DATA_UNAVAILABLE", None, "execution_failed"),
        ("DATASET_NOT_FOUND", None, "not_found"),
        ("UNEXPECTED_NODE_FAILURE", None, "internal_error"),
        ("SOMETHING_NEW", "execution", "execution_failed"),
        ("SOMETHING_NEW", None, "error"),
    ],
)
def test_error_categories(code: str | None, kind: str | None, category: str | None) -> None:
    assert error_category(code, kind) == category


@pytest.mark.parametrize(
    ("task", "attempt", "kind"),
    [
        ("route", 1, "initial"),
        ("plan", 1, "initial"),
        ("plan", 2, "planner_repair"),
        ("ml_plan", 3, "planner_repair"),
        ("report", 2, "grounding_regeneration"),
        ("route", 2, "retry"),
    ],
)
def test_retry_kind(task: str, attempt: int, kind: str) -> None:
    assert retry_kind(task, attempt) == kind


# --- tracer selection -------------------------------------------------------------------------


def test_tracing_is_off_by_default_and_needs_no_credentials() -> None:
    settings = make_settings()

    assert settings.langfuse_enabled is False
    assert factory.build_tracer(settings) is NOOP_TRACER


@pytest.mark.parametrize(
    "missing", ["langfuse_base_url", "langfuse_public_key", "langfuse_secret_key"]
)
def test_incomplete_configuration_disables_tracing_without_failing(
    missing: str, caplog: pytest.LogCaptureFixture
) -> None:
    values: dict[str, Any] = {
        "langfuse_enabled": True,
        "langfuse_base_url": "http://langfuse-web:3000",
        "langfuse_public_key": "pk-lf-x",
        "langfuse_secret_key": TEST_SECRET_KEY,
        missing: None,
    }

    with caplog.at_level(logging.WARNING):
        tracer = factory.build_tracer(make_settings(**values))

    assert tracer is NOOP_TRACER
    assert [r.__dict__.get("reason") for r in caplog.records] == ["incomplete_configuration"]
    assert TEST_SECRET_KEY not in caplog.text


def test_complete_configuration_builds_the_langfuse_tracer() -> None:
    settings = make_settings(
        langfuse_enabled=True,
        langfuse_base_url="http://127.0.0.1:9",
        langfuse_public_key=f"pk-lf-{uuid.uuid4().hex}",
        langfuse_secret_key=TEST_SECRET_KEY,
    )

    tracer = factory.build_tracer(settings)

    assert isinstance(tracer, LangfuseTracer)
    assert tracer.name == "langfuse"
    assert isinstance(settings.langfuse_secret_key, SecretStr)
    assert TEST_SECRET_KEY not in repr(settings)
    tracer.shutdown()


def test_a_client_that_cannot_be_built_disables_tracing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(**kwargs: Any) -> None:
        raise ValueError(TEST_SECRET_KEY)

    import app.observability.langfuse_tracer as module

    monkeypatch.setattr(module, "LangfuseTracer", broken)
    settings = make_settings(
        langfuse_enabled=True,
        langfuse_base_url="http://x",
        langfuse_public_key="pk",
        langfuse_secret_key="sk",
    )

    with caplog.at_level(logging.WARNING):
        assert factory.build_tracer(settings) is NOOP_TRACER
    assert [r.__dict__.get("reason") for r in caplog.records] == ["client_error"]
    assert TEST_SECRET_KEY not in caplog.text


# --- trace internals ---------------------------------------------------------------------------


def test_noop_trace_and_tracer_do_nothing() -> None:
    from app.llm.structured import LLMCallRecord, LLMCallStart

    trace = noop_start()
    assert trace is NOOP_TRACE
    assert isinstance(trace, NoopTrace)
    call = LLMCallStart(
        task="route", provider="p", model="m", prompt_version="v", attempt=1, max_output_tokens=1
    )
    record = LLMCallRecord(
        task="route", provider="p", model="m", prompt_version="v", attempt=1, status="ok",
        latency_ms=1.0,
    )  # fmt: skip
    trace.start_node("n", {})
    trace.end_node("n", status="ok", error_code=None, metadata={})
    trace.event("e", {})
    trace.llm_call_started(call)
    trace.llm_call_finished(record)
    trace.finish(status="succeeded", error_code=None, metadata={})
    NOOP_TRACER.shutdown()
    assert trace.trace_id is None


def noop_start() -> Any:
    return NOOP_TRACER.start_workflow(START)


def test_unknown_node_and_unannounced_llm_calls_are_handled() -> None:
    from app.llm.structured import LLMCallRecord

    tracer, exporter = memory_tracer()
    trace = tracer.start_workflow(START)
    assert isinstance(trace, LangfuseWorkflowTrace)
    trace.end_node("never_started", status="ok", error_code=None, metadata={})
    trace.llm_call_finished(
        LLMCallRecord(
            task="route",
            provider="fake",
            model="m",
            prompt_version="v",
            attempt=1,
            status="ok",
            latency_ms=1.0,
        )
    )
    trace.finish(status="succeeded", error_code=None, metadata={})

    names = [s.name for s in exported(tracer, exporter)]
    tracer.shutdown()
    assert "llm.route" in names
    assert "never_started" not in names


def test_a_broken_trace_stops_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    tracer, _ = memory_tracer()
    trace = tracer.start_workflow(START)
    assert isinstance(trace, LangfuseWorkflowTrace)
    calls: list[str] = []

    def failing(*args: Any, **kwargs: Any) -> None:
        calls.append("x")
        raise RuntimeError

    monkeypatch.setattr(trace._root, "start_observation", failing)
    trace.start_node("a", {})
    trace.start_node("b", {})
    trace.event("c", {})

    assert calls == ["x"]  # after the first failure the trace is inert
    assert trace._broken is True
    tracer.shutdown()


def test_sdk_and_exporter_loggers_are_quiet() -> None:
    configure_logging("DEBUG", "json")

    for name in ("langfuse", "opentelemetry"):
        assert name in QUIET_LOGGERS
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


def test_spans_identify_the_service_not_an_unknown_process() -> None:
    tracer, exporter = memory_tracer()
    tracer.start_workflow(START).finish(status="succeeded", error_code=None, metadata={})
    tracer.flush()

    resources = {
        dict(s.resource.attributes).get("service.name") for s in exporter.get_finished_spans()
    }
    tracer.shutdown()
    assert resources == {"ai-data-analyst-api"}
