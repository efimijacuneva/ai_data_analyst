"""Workflow tracing with the real Langfuse SDK, exported into memory.

Every assertion is on the OpenTelemetry spans the SDK would send to Langfuse, so these
tests check the actual telemetry payload (structure, metadata, privacy), offline.
"""

from collections.abc import Iterator
from typing import Any

import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.agents.state import WorkflowState
from app.agents.workflow import build_agent_components
from app.llm.errors import LLMTimeoutError
from app.llm.providers.fake import FakeLLMProvider
from app.observability.langfuse_tracer import LangfuseTracer
from tests.agent_fakes import (
    GOOD_NARRATIVE,
    REVENUE_BY_CATEGORY,
    ROUTE_ANALYSIS,
    FakeContextTool,
    plan_reply,
    run_llm_workflow,
    run_workflow,
)
from tests.conftest import make_settings
from tests.ml_fakes import training_result
from tests.tracing_fakes import (
    TEST_SECRET_KEY,
    Span,
    everything_exported,
    exported,
    memory_tracer,
)
from tests.unit.test_agent_ml import ML_PLAN, ROUTE_ML, FakeMLTool, facts_responder, ml_context

BAD_PLAN: dict[str, Any] = {"select": ["no_such_column"], "limit": 5}


@pytest.fixture
def tracing() -> Iterator[tuple[LangfuseTracer, InMemorySpanExporter]]:
    tracer, exporter = memory_tracer()
    yield tracer, exporter
    tracer.shutdown()


def provider(**script: list[Any]) -> FakeLLMProvider:
    defaults: dict[str, list[Any]] = {
        "route": [ROUTE_ANALYSIS],
        "plan": [plan_reply(REVENUE_BY_CATEGORY)],
        "report": [GOOD_NARRATIVE],
    }
    return FakeLLMProvider(script={**defaults, **script})  # type: ignore[dict-item]


def run_ml(tracer: LangfuseTracer, tool: FakeMLTool | None = None) -> WorkflowState:
    fake = FakeLLMProvider(
        script={
            "route": [ROUTE_ML],
            "ml_plan": [{"decision": "plan", "plan": ML_PLAN, "reason": None}],
        },
        responder=facts_responder,
    )
    components = build_agent_components(make_settings(), provider=fake)
    return run_workflow(
        planner=components.planner,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        ml_planner=components.ml_planner,
        ml_training_tool=tool or FakeMLTool(),
        context_tool=FakeContextTool(ml_context()),
        max_planning_attempts=2,
        question="Can you predict the label?",
        tracer=tracer,
    )


def by_name(spans: list[Span], name: str) -> list[Span]:
    return [s for s in spans if s.name == name]


def root_of(spans: list[Span]) -> Span:
    [root] = by_name(spans, "workflow")
    return root


# --- one trace per workflow --------------------------------------------------------------------


def test_one_workflow_is_one_trace_keyed_by_the_workflow_id(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(), tracer=tracer)
    spans = exported(tracer, exporter)

    expected_trace = Langfuse.create_trace_id(seed=str(state.workflow_id))
    assert {s.trace_id for s in spans} == {expected_trace}
    root = root_of(spans)
    assert root.parent_id is None or root.attributes.get("langfuse.internal.as_root")
    assert root.type == "agent"
    assert root.metadata["workflow_id"] == str(state.workflow_id)
    for span in spans:
        assert span.attributes["langfuse.trace.name"] == "ai-data-analyst.workflow"
        assert span.trace_metadata["workflow_id"] == str(state.workflow_id)
        assert span.attributes["user.id"] == str(state.user_id)


def test_two_workflows_are_two_traces(tracing: Any) -> None:
    tracer, exporter = tracing

    first = run_llm_workflow(provider(), tracer=tracer)
    second = run_llm_workflow(provider(), tracer=tracer)

    traces = {s.trace_id for s in exported(tracer, exporter)}
    assert traces == {
        Langfuse.create_trace_id(seed=str(first.workflow_id)),
        Langfuse.create_trace_id(seed=str(second.workflow_id)),
    }


def test_final_trace_metadata_and_status(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(), tracer=tracer)
    spans = exported(tracer, exporter)

    [result] = by_name(spans, "workflow.result")
    final = result.trace_metadata
    assert (final["status"], final["route"], final["intent"]) == (
        "succeeded",
        "analysis",
        "analysis",
    )
    assert final["llm_call_count"] == "3"
    assert final["planning_attempts"] == "1"
    assert int(final["llm_tokens_total"]) == sum(c.usage.total or 0 for c in state.llm_calls)
    assert root_of(spans).metadata["status"] == "succeeded"
    assert "status:succeeded" in result.attributes["langfuse.trace.tags"]


# --- nodes ------------------------------------------------------------------------------------


def test_every_executed_node_is_an_observation_with_status_and_timing(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(), tracer=tracer)
    spans = exported(tracer, exporter)

    root = root_of(spans)
    nodes = [s for s in spans if s.parent_id == root.span_id and s.type != "event"]
    assert sorted(s.name for s in nodes) == sorted(state.visited_nodes)
    for node in nodes:
        assert node.metadata["status"] == "ok"
        assert node.metadata["node"] == node.name
        assert root.start_ns <= node.start_ns <= node.end_ns <= root.end_ns
    types = {s.name: s.type for s in nodes}
    assert types["analysis_executor"] == "tool"
    assert types["analysis_validator"] == "guardrail"
    [router] = by_name(spans, "orchestrator")
    assert (router.metadata["intent"], router.metadata["route"]) == ("analysis", "analysis")
    [executor] = by_name(spans, "analysis_executor")
    assert executor.metadata["row_count"] == 3


def test_failed_node_is_an_error_with_a_category(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(plan=[LLMTimeoutError()]), tracer=tracer)
    spans = exported(tracer, exporter)

    assert state.status == "failed"
    [planner] = by_name(spans, "analysis_planner")
    assert planner.attributes["langfuse.observation.level"] == "ERROR"
    assert planner.metadata["error_code"] == "LLM_TIMEOUT"
    assert planner.metadata["error_category"] == "timeout"
    [result] = by_name(spans, "workflow.result")
    assert result.trace_metadata["error_category"] == "timeout"
    assert result.trace_metadata["failed_node"] == "analysis_planner"


# --- LLM generations ------------------------------------------------------------------------


def test_every_llm_call_is_a_generation_with_usage_and_metadata(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(), tracer=tracer)
    spans = exported(tracer, exporter)

    generations = [s for s in spans if s.type == "generation"]
    assert [g.name for g in generations] == ["llm.route", "llm.plan", "llm.report"]
    nodes = {s.span_id: s.name for s in spans}
    assert [nodes[g.parent_id] for g in generations if g.parent_id] == [
        "orchestrator", "analysis_planner", "report_narrative",
    ]  # fmt: skip
    for generation, record in zip(generations, state.llm_calls, strict=True):
        assert generation.attributes["langfuse.observation.model.name"] == record.model
        meta = generation.metadata
        assert (meta["task"], meta["provider"], meta["prompt_version"]) == (
            record.task, record.provider, record.prompt_version,
        )  # fmt: skip
        assert (meta["attempt"], meta["status"], meta["retry_kind"]) == (1, "ok", "initial")
        assert float(meta["latency_ms"]) == record.latency_ms  # floats export as strings
        usage = generation.attributes["langfuse.observation.usage_details"]
        assert usage == (
            f'{{"input": {record.usage.input}, "output": {record.usage.output}, '
            f'"total": {record.usage.total}}}'
        )
        assert "langfuse.observation.cost_details" not in generation.attributes  # no invented cost


def test_failed_llm_call_is_an_error_generation(tracing: Any) -> None:
    tracer, exporter = tracing

    run_llm_workflow(provider(route=[LLMTimeoutError()]), tracer=tracer)

    [generation] = [s for s in exported(tracer, exporter) if s.type == "generation"]
    assert generation.attributes["langfuse.observation.level"] == "ERROR"
    assert generation.attributes["langfuse.observation.status_message"] == "LLM_TIMEOUT"
    assert generation.metadata["error_category"] == "timeout"


# --- retries -------------------------------------------------------------------------------


def test_planner_repair_is_distinguishable(tracing: Any) -> None:
    tracer, exporter = tracing

    run_llm_workflow(
        provider(plan=[plan_reply(BAD_PLAN), plan_reply(REVENUE_BY_CATEGORY)]), tracer=tracer
    )
    spans = exported(tracer, exporter)

    planners = sorted(by_name(spans, "analysis_planner"), key=lambda s: s.start_ns)
    assert [(p.metadata["attempt"], p.metadata["retry_kind"]) for p in planners] == [
        (1, "initial"), (2, "planner_repair"),
    ]  # fmt: skip
    validators = sorted(by_name(spans, "analysis_validator"), key=lambda s: s.start_ns)
    assert [(v.metadata["valid"], v.metadata.get("issue_codes")) for v in validators] == [
        (False, "unknown_column"), (True, None),
    ]  # fmt: skip
    plans = [s for s in spans if s.name == "llm.plan"]
    assert sorted((g.metadata["attempt"], g.metadata["retry_kind"]) for g in plans) == [
        (1, "initial"), (2, "planner_repair"),
    ]  # fmt: skip
    assert len({s.trace_id for s in spans}) == 1  # repairs never start a new trace


def test_grounding_regeneration_and_fallback_are_distinguishable(tracing: Any) -> None:
    tracer, exporter = tracing
    invented = {**GOOD_NARRATIVE, "summary": "Games made 71% of revenue."}

    regenerated = run_llm_workflow(provider(report=[invented, GOOD_NARRATIVE]), tracer=tracer)
    fallback = run_llm_workflow(provider(report=[invented]), tracer=tracer)
    spans = exported(tracer, exporter)

    def of(state: WorkflowState, name: str) -> list[Span]:
        trace = Langfuse.create_trace_id(seed=str(state.workflow_id))
        return [s for s in spans if s.trace_id == trace and s.name == name]

    assert [g.metadata["retry_kind"] for g in of(regenerated, "llm.report")] == [
        "initial", "grounding_regeneration",
    ]  # fmt: skip
    [passed] = of(regenerated, "grounding")
    assert (passed.metadata["grounding"], passed.metadata["llm_attempts"]) == ("passed", 2)
    [failed] = of(fallback, "grounding")
    assert failed.metadata["grounding"] == "fallback"
    assert failed.metadata["narrative_source"] == "fact_only"
    assert failed.metadata["rejected_issue_count"] >= 1
    assert failed.metadata["rejected_issue_kinds"] == "number"
    [narrative] = of(fallback, "report_narrative")
    assert narrative.metadata["error_code"] == "REPORT_GROUNDING_FAILED"  # non-fatal, recorded
    assert fallback.status == "succeeded"


# --- MLflow linkage ---------------------------------------------------------------------------


@pytest.mark.parametrize("task", ["classification", "regression"])
def test_ml_trace_links_the_mlflow_run(tracing: Any, task: str) -> None:
    tracer, exporter = tracing
    result = training_result(task)

    state = run_ml(tracer, FakeMLTool(result))
    spans = exported(tracer, exporter)

    assert state.status == "succeeded"
    [trainer] = by_name(spans, "ml_trainer")
    assert trainer.type == "tool"
    assert trainer.metadata["mlflow_run_id"] == result.tracking.run_id == "abc123"
    assert trainer.metadata["model_id"] == str(result.model_id)
    assert trainer.metadata["task_type"] == task
    [final] = by_name(spans, "workflow.result")
    assert final.trace_metadata["mlflow_run_id"] == "abc123"
    assert final.trace_metadata["mlflow_experiment_id"] == "1"
    assert final.trace_metadata["model_id"] == str(result.model_id)
    assert final.trace_metadata["route"] == "ml"
    assert [g.name for g in spans if g.type == "generation"] == [
        "llm.route",
        "llm.ml_plan",
        "llm.report",
    ]


# --- privacy ---------------------------------------------------------------------------------

QUESTION = "total revenue by category"


def test_telemetry_holds_no_question_prompt_completion_rows_or_secrets(tracing: Any) -> None:
    tracer, exporter = tracing

    state = run_llm_workflow(provider(), tracer=tracer, question=QUESTION)
    payload = everything_exported(exported(tracer, exporter))

    assert state.status == "succeeded"
    forbidden = [
        QUESTION,                              # the question
        "You are the",                          # system prompts
        "<user_question>", "<dataset_context>",  # user messages
        '"decision"', "product_category",       # completions (the plan JSON)
        GOOD_NARRATIVE["summary"],              # the narrative text
        "Games", "179.97",                      # dataset/result values
        TEST_SECRET_KEY, "Authorization", "Bearer",
    ]  # fmt: skip
    for text in forbidden:
        assert text not in payload, text
    for span in exported(tracer, exporter):
        for key in ("langfuse.observation.input", "langfuse.observation.output"):
            assert span.attributes.get(key) in (None, "null")


def test_ml_telemetry_holds_no_features_or_predictions(tracing: Any) -> None:
    tracer, exporter = tracing
    result = training_result()

    run_ml(tracer, FakeMLTool(result))
    payload = everything_exported(exported(tracer, exporter))

    for text in (
        "feature_importance",
        "confusion",
        '"yes"',
        "income",
        "segment",
        "Can you predict",
    ):
        assert text not in payload, text
    for metric in result.evaluation.test_metrics.values():
        if metric is not None:
            assert str(metric) not in payload
