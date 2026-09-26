"""Observability failures never affect the workflow.

Simulated: SDK exceptions at every stage, a bug in our own metadata extraction, a
failing tracer or listener, and a Langfuse server that is unreachable, rejects the
credentials, errors, answers garbage or hangs (a local HTTP server; no internet).
"""

import logging
import socket
import time
from typing import Any

import pytest
from langfuse._client.span import LangfuseObservationWrapper

from app.agents import observation
from app.agents.outputs import RouteDecision
from app.agents.state import WorkflowState
from app.llm.base import StructuredRequest
from app.llm.providers.fake import FakeLLMProvider
from app.llm.structured import LLMCallRecord, LLMCallRecorder, generate
from app.observability import langfuse_tracer
from app.observability.base import NOOP_TRACE, WorkflowTrace, WorkflowTraceStart
from tests.agent_fakes import (
    GOOD_NARRATIVE,
    REVENUE_BY_CATEGORY,
    ROUTE_ANALYSIS,
    plan_reply,
    run_llm_workflow,
)
from tests.tracing_fakes import (
    TEST_SECRET_KEY,
    RecordingTrace,
    RecordingTracer,
    broken_langfuse,
    http_tracer,
    memory_tracer,
)

SECRET_IN_ERROR = f"upstream said: key {TEST_SECRET_KEY} rejected"


def provider() -> FakeLLMProvider:
    return FakeLLMProvider(
        script={
            "route": [ROUTE_ANALYSIS],
            "plan": [plan_reply(REVENUE_BY_CATEGORY)],
            "report": [GOOD_NARRATIVE],
        }
    )


def baseline() -> WorkflowState:
    return run_llm_workflow(provider())


def same_outcome(state: WorkflowState, reference: WorkflowState) -> None:
    assert state.status == reference.status == "succeeded"
    assert state.visited_nodes == reference.visited_nodes
    assert state.analysis_plan == reference.analysis_plan
    assert state.analysis_result == reference.analysis_result
    assert state.report_data is not None
    assert reference.report_data is not None
    assert state.report_data.narrative == reference.report_data.narrative


def boom(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(SECRET_IN_ERROR)


# --- SDK exceptions -----------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["start_observation", "update", "end", "create_event"])
def test_sdk_exceptions_never_fail_the_workflow(
    method: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tracer, _ = memory_tracer()
    monkeypatch.setattr(LangfuseObservationWrapper, method, boom)
    if method == "start_observation":
        monkeypatch.setattr(tracer._client, "start_observation", boom)

    with caplog.at_level(logging.WARNING):
        state = run_llm_workflow(provider(), tracer=tracer)
    tracer.shutdown()

    same_outcome(state, baseline())
    records = [r for r in caplog.records if r.getMessage() == "observability_error"]
    assert records  # recorded once per trace, then the trace goes quiet
    assert len(records) == 1
    assert records[0].__dict__["error_type"] == "RuntimeError"
    assert TEST_SECRET_KEY not in caplog.text
    assert "upstream said" not in caplog.text


def test_propagate_attributes_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    tracer, _ = memory_tracer()
    monkeypatch.setattr(langfuse_tracer, "propagate_attributes", boom)

    state = run_llm_workflow(provider(), tracer=tracer)
    tracer.shutdown()

    same_outcome(state, baseline())


def test_a_bug_in_our_own_metadata_extraction_is_contained(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tracer, _ = memory_tracer()
    for name in ("node_start_metadata", "node_end_metadata", "workflow_summary"):
        monkeypatch.setattr(observation, name, boom)

    with caplog.at_level(logging.WARNING):
        state = run_llm_workflow(provider(), tracer=tracer)
    tracer.shutdown()

    same_outcome(state, baseline())
    assert "observability_error" in caplog.text
    assert TEST_SECRET_KEY not in caplog.text


class _ExplodingTracer:
    name = "exploding"

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        raise ConnectionError(SECRET_IN_ERROR)

    def shutdown(self) -> None:
        raise ConnectionError(SECRET_IN_ERROR)


class _ExplodingTrace(RecordingTrace):
    def start_node(self, *args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    def end_node(self, *args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    def event(self, *args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    def llm_call_started(self, *args: Any) -> None:
        raise TimeoutError

    def llm_call_finished(self, *args: Any) -> None:
        raise TimeoutError

    def finish(self, *args: Any, **kwargs: Any) -> None:
        raise TimeoutError


class _TracerOf:
    name = "fixed"

    def __init__(self, trace: WorkflowTrace) -> None:
        self.trace = trace

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        return self.trace

    def shutdown(self) -> None:
        return None


@pytest.mark.parametrize("tracer", [_ExplodingTracer(), _TracerOf(_ExplodingTrace())])
def test_a_failing_tracer_or_trace_is_contained(
    tracer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        state = run_llm_workflow(provider(), tracer=tracer)

    same_outcome(state, baseline())
    assert TEST_SECRET_KEY not in caplog.text


def test_start_trace_falls_back_to_the_noop_trace() -> None:
    start = WorkflowTraceStart(
        workflow_id=__import__("uuid").uuid4(),
        user_id=__import__("uuid").uuid4(),
        dataset_id=__import__("uuid").uuid4(),
        requested_version_id=None,
        request_id=None,
    )

    assert observation.start_trace(_ExplodingTracer(), start) is NOOP_TRACE


def test_a_failing_llm_listener_never_fails_the_call(caplog: pytest.LogCaptureFixture) -> None:
    recorder = LLMCallRecorder()
    recorder.listener = _ExplodingTrace()
    fake = FakeLLMProvider(script={"route": [RouteDecision(intent="analysis", reason="r")]})
    request = StructuredRequest(
        task="route", system="s", user="u", schema_name="n", json_schema={},
        max_output_tokens=10, prompt_version="v",
    )  # fmt: skip

    with caplog.at_level(logging.WARNING):
        result = generate(fake, request, RouteDecision, recorder=recorder)

    assert result.value.intent == "analysis"
    assert isinstance(recorder.drain()[0], LLMCallRecord)
    assert caplog.text.count("llm_call_listener_failed") == 2


def test_the_listener_is_detached_after_the_run() -> None:
    tracer = RecordingTracer()
    from app.agents.workflow import build_agent_components
    from tests.conftest import make_settings

    components = build_agent_components(make_settings(), provider=provider())
    from tests.agent_fakes import run_workflow

    run_workflow(
        planner=components.planner,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        tracer=tracer,
    )

    assert components.llm_calls.listener is None
    assert len(tracer.traces) == 1


# --- a broken or unreachable Langfuse server ---------------------------------------------------


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_and_flush(
    base_url: str, caplog: pytest.LogCaptureFixture
) -> tuple[WorkflowState, float, float]:
    tracer = http_tracer(base_url)
    with caplog.at_level(logging.DEBUG):
        started = time.perf_counter()
        state = run_llm_workflow(provider(), tracer=tracer)
        workflow_seconds = time.perf_counter() - started
        started = time.perf_counter()
        tracer.shutdown()  # the only blocking step: at application shutdown
        flush_seconds = time.perf_counter() - started
    return state, workflow_seconds, flush_seconds


@pytest.mark.parametrize("mode", ["unauthorized", "error", "malformed", "slow"])
def test_broken_langfuse_server(mode: str, caplog: pytest.LogCaptureFixture) -> None:
    with broken_langfuse(mode) as (base_url, handler):
        state, workflow_seconds, flush_seconds = _run_and_flush(base_url, caplog)

    same_outcome(state, baseline())
    assert workflow_seconds < 5  # exporting never happens on the request path
    assert flush_seconds < 20  # bounded by LANGFUSE_TIMEOUT_SECONDS (+ SDK retries)
    assert handler.requests  # the SDK did try to export
    assert all(r["path"].endswith("/otel/v1/traces") for r in handler.requests)
    assert TEST_SECRET_KEY not in caplog.text
    assert all(TEST_SECRET_KEY not in str(r.__dict__) for r in caplog.records)


def test_unreachable_langfuse(caplog: pytest.LogCaptureFixture) -> None:
    state, workflow_seconds, flush_seconds = _run_and_flush(
        f"http://127.0.0.1:{_closed_port()}", caplog
    )

    same_outcome(state, baseline())
    assert workflow_seconds < 5
    assert flush_seconds < 20
    assert TEST_SECRET_KEY not in caplog.text


# --- remaining defensive paths ------------------------------------------------------------------


def test_a_graph_crash_closes_the_trace_as_failed_and_still_raises() -> None:
    from app.agents.nodes import WorkflowContext
    from app.agents.workflow import AnalysisWorkflow
    from tests.agent_fakes import (
        DATASET_ID,
        USER_ID,
        FakeContextTool,
        FakeExecutionTool,
        ScriptedPlanner,
        schema_validator,
    )

    class CrashingGraph:
        def invoke(self, *args: Any, **kwargs: Any) -> Any:
            raise MemoryError

    tracer = RecordingTracer()
    context = WorkflowContext(
        dataset_context_tool=FakeContextTool(),
        execution_tool=FakeExecutionTool(),
        planner=ScriptedPlanner(REVENUE_BY_CATEGORY),
        validate_plan=schema_validator,
        tracer=tracer,
    )

    with pytest.raises(MemoryError):
        AnalysisWorkflow(context, graph=CrashingGraph()).run(  # type: ignore[arg-type]
            owner_id=USER_ID, dataset_id=DATASET_ID, question="q"
        )

    [trace] = tracer.traces
    assert trace.calls[-1] == ("finish", ("failed", "UNEXPECTED_WORKFLOW_FAILURE", {}))
    assert context.llm_calls.listener is None


def test_flush_and_shutdown_failures_are_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tracer, _ = memory_tracer()
    monkeypatch.setattr(tracer._client, "flush", boom)
    monkeypatch.setattr(tracer._client, "shutdown", boom)

    with caplog.at_level(logging.WARNING):
        tracer.flush()
        tracer.shutdown()

    assert [r.__dict__["operation"] for r in caplog.records] == ["flush", "shutdown"]
    assert TEST_SECRET_KEY not in caplog.text


def test_summary_without_a_narrative() -> None:
    from app.agents.report import ReportData

    state = run_llm_workflow(provider())
    assert state.report_data is not None
    bare: ReportData = state.report_data.model_copy(update={"narrative": None})

    assert observation._narrative(bare) == {}
