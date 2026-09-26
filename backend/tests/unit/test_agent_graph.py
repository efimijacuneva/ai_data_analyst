"""The LangGraph workflow with fake tools: routing, failures and termination.

The real nodes, routing functions and schema validation run; only the tools (data
access) and the planner are scripted.
"""

import logging
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.runtime import Runtime

from app.agents import graph as graph_module
from app.agents import nodes
from app.agents.graph import (
    after_executor,
    after_orchestrator,
    after_validator,
    build_analysis_graph,
    checkpoint_serializer,
    state_types,
)
from app.agents.models import ValidationResult
from app.agents.planner import PlanningError, UnsupportedRequestError
from app.agents.state import WorkflowState
from app.agents.visualization import VisualizationError
from app.core.errors import AppError
from app.services.analysis.errors import (
    DatasetDataUnavailableError,
    InvalidPlanError,
    PlanIssue,
    QueryExecutionError,
    QueryResourceLimitError,
    QueryTimeoutError,
    ResultTooLargeError,
)
from app.services.analysis.plan import AnalysisPlan
from app.services.datasets import DatasetNotFoundError, DatasetVersionNotFoundError
from app.services.storage.base import StorageUnavailableError
from tests.agent_fakes import (
    DATASET_ID,
    REVENUE_BY_CATEGORY,
    USER_ID,
    VERSION_ID,
    FakeContextTool,
    FakeExecutionTool,
    ScriptedPlanner,
    run_workflow,
    sales_context,
)

HAPPY_PATH = [
    "orchestrator",
    "dataset_context",
    "analysis_planner",
    "analysis_validator",
    "analysis_executor",
    "visualization_planner",
    "report_preparation",
    "report_narrative",
    "complete",
]
BAD_PLAN: dict[str, Any] = {"select": ["no_such_column"], "limit": 5}


# --- happy path -------------------------------------------------------------------------------


def test_happy_path_visits_every_node_in_order() -> None:
    executor = FakeExecutionTool()

    state = run_workflow(execution_tool=executor)

    assert state.status == "succeeded"
    assert state.visited_nodes == HAPPY_PATH
    assert all(step.status == "ok" for step in state.steps)
    assert state.fatal_error is None
    assert state.route == "analysis"
    assert state.analysis_plan == AnalysisPlan.model_validate(REVENUE_BY_CATEGORY)
    assert state.validation_result == ValidationResult(valid=True, issues=[], attempt=1)
    assert state.visualization_spec is not None
    assert state.visualization_spec.chart_type == "bar"
    assert state.report_data is not None
    assert state.report_data.provenance.planner == "scripted"
    # The executor got the validated plan, pinned to the version the context resolved.
    [call] = executor.calls
    assert (call.dataset_id, call.version_id) == (DATASET_ID, VERSION_ID)
    assert call.plan == state.analysis_plan


def test_requested_version_is_passed_to_the_context_tool() -> None:
    context_tool = FakeContextTool()

    run_workflow(context_tool=context_tool)

    assert [(c.dataset_id, c.version_id) for c in context_tool.calls] == [(DATASET_ID, None)]


# --- planner failures -----------------------------------------------------------------------


def test_unsupported_question_is_a_planning_failure() -> None:
    executor = FakeExecutionTool()

    state = run_workflow(
        planner=ScriptedPlanner(UnsupportedRequestError()), execution_tool=executor
    )

    assert state.status == "planning_failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.code, state.fatal_error.node) == (
        "UNSUPPORTED_REQUEST",
        "analysis_planner",
    )
    assert state.visited_nodes == [
        "orchestrator",
        "dataset_context",
        "analysis_planner",
        "handle_failure",
    ]
    assert executor.calls == []


def test_generic_planner_error() -> None:
    state = run_workflow(planner=ScriptedPlanner(PlanningError("provider down")))

    assert state.status == "planning_failed"
    assert state.fatal_error is not None
    assert state.fatal_error.code == "PLANNING_FAILED"


@pytest.mark.parametrize(
    "output",
    [
        "SELECT * FROM users; DROP TABLE users",  # SQL text instead of a plan
        {"__import__": "os"},  # arbitrary object / "code"
        lambda: None,
    ],
)
def test_planner_output_that_is_not_a_plan_never_reaches_the_executor(output: Any) -> None:
    executor = FakeExecutionTool()
    planner = ScriptedPlanner(output)
    if isinstance(output, dict):  # ScriptedPlanner would validate dicts: return them raw
        planner.outputs = [_Raw(output)]

    state = run_workflow(planner=planner, execution_tool=executor)

    assert state.status == "validation_failed"
    assert state.fatal_error is not None
    assert state.fatal_error.code == "PLAN_NOT_STRUCTURED"
    assert executor.calls == []
    assert "analysis_executor" not in state.visited_nodes


class _Raw:
    def __init__(self, value: Any) -> None:
        self.value = value


def test_structurally_invalid_plan_from_planner_is_rejected() -> None:
    executor = FakeExecutionTool()

    state = run_workflow(
        planner=ScriptedPlanner({"sql": "DROP TABLE users"}), execution_tool=executor
    )

    assert state.status == "validation_failed"
    assert state.fatal_error is not None
    assert state.fatal_error.code == "INVALID_ANALYSIS_PLAN"
    assert [i.code for i in state.fatal_error.details] == ["extra_forbidden"]
    assert executor.calls == []


def test_plan_built_without_validation_is_caught_by_the_validator() -> None:
    executor = FakeExecutionTool()
    # model_construct skips validation (limit must be >= 1): the validator re-validates.
    sneaky = AnalysisPlan.model_construct(select=["region"], limit=0)

    state = run_workflow(planner=ScriptedPlanner(sneaky), execution_tool=executor)

    assert state.status == "validation_failed"
    assert state.visited_nodes[-2:] == ["analysis_validator", "handle_failure"]
    assert executor.calls == []


# --- validation ------------------------------------------------------------------------------


def test_invalid_plan_never_reaches_the_executor() -> None:
    executor = FakeExecutionTool()

    state = run_workflow(planner=ScriptedPlanner(BAD_PLAN), execution_tool=executor)

    assert state.status == "validation_failed"
    assert state.fatal_error is not None
    assert state.fatal_error.code == "INVALID_ANALYSIS_PLAN"
    assert [(i.path, i.code) for i in state.fatal_error.details] == [
        ("select[0]", "unknown_column")
    ]
    assert state.validation_result is not None
    assert state.validation_result.valid is False
    assert "analysis_executor" not in state.visited_nodes
    assert executor.calls == []


def test_repair_loop_uses_validator_feedback_and_can_succeed() -> None:
    planner = ScriptedPlanner(BAD_PLAN, REVENUE_BY_CATEGORY)

    state = run_workflow(planner=planner, max_planning_attempts=2)

    assert state.status == "succeeded"
    assert state.planning_attempts == 2
    assert [r.attempt for r in planner.requests] == [1, 2]
    assert planner.requests[0].feedback == ()
    assert [i.code for i in planner.requests[1].feedback] == ["unknown_column"]
    assert state.visited_nodes[:6] == [
        "orchestrator", "dataset_context",
        "analysis_planner", "analysis_validator",
        "analysis_planner", "analysis_validator",
    ]  # fmt: skip
    assert "Plan attempt 1 was invalid; re-planning." in state.warnings


def test_repair_loop_is_bounded_and_terminates() -> None:
    planner = ScriptedPlanner(BAD_PLAN)  # never gets better
    executor = FakeExecutionTool()

    state = run_workflow(planner=planner, max_planning_attempts=3, execution_tool=executor)

    assert state.status == "validation_failed"
    assert len(planner.requests) == 3
    assert state.visited_nodes.count("analysis_planner") == 3
    assert executor.calls == []


def test_engine_side_validation_is_respected() -> None:
    issue = PlanIssue(path="select[0]", code="unknown_column", message="Unknown column.")
    executor = FakeExecutionTool(error=InvalidPlanError([issue]))

    state = run_workflow(execution_tool=executor)

    assert state.status == "validation_failed"
    assert state.fatal_error is not None
    assert state.fatal_error.node == "analysis_executor"


# --- dataset / execution failures -----------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (DatasetNotFoundError(), "DATASET_NOT_FOUND"),
        (DatasetVersionNotFoundError(), "DATASET_VERSION_NOT_FOUND"),
    ],
)
def test_missing_or_foreign_dataset_stops_before_planning(error: AppError, code: str) -> None:
    planner = ScriptedPlanner(REVENUE_BY_CATEGORY)

    state = run_workflow(context_tool=FakeContextTool(error=error), planner=planner)

    assert state.status == "failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.kind, state.fatal_error.code, state.fatal_error.http_status) == (
        "not_found", code, 404,
    )  # fmt: skip
    assert planner.requests == []
    assert state.visited_nodes == ["orchestrator", "dataset_context", "handle_failure"]


@pytest.mark.parametrize(
    ("error", "code", "http_status"),
    [
        (ResultTooLargeError(), "RESULT_TOO_LARGE", 422),
        (QueryTimeoutError(), "QUERY_TIMEOUT", 422),
        (QueryResourceLimitError(), "QUERY_RESOURCE_LIMIT", 422),
        (QueryExecutionError(), "QUERY_EXECUTION_FAILED", 422),
        (DatasetDataUnavailableError(), "DATASET_DATA_UNAVAILABLE", 500),
        (StorageUnavailableError(), "STORAGE_UNAVAILABLE", 503),
    ],
)
def test_execution_failures(error: AppError, code: str, http_status: int) -> None:
    state = run_workflow(execution_tool=FakeExecutionTool(error=error))

    assert state.status == "execution_failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.code, state.fatal_error.http_status) == (code, http_status)
    assert state.visited_nodes[-2:] == ["analysis_executor", "handle_failure"]
    assert state.analysis_result is None
    assert state.report_data is None


def test_dataset_deleted_between_planning_and_execution_is_not_found() -> None:
    state = run_workflow(execution_tool=FakeExecutionTool(error=DatasetNotFoundError()))

    assert state.status == "failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.kind, state.fatal_error.http_status) == ("not_found", 404)


def test_visualization_failure_is_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> None:
        raise VisualizationError("no chart")

    monkeypatch.setattr(nodes, "plan_visualization", broken)

    state = run_workflow()

    assert state.status == "succeeded"
    assert state.visualization_spec is None
    assert state.report_data is not None
    assert state.report_data.visualization is None
    assert [e.code for e in state.errors] == ["VISUALIZATION_UNAVAILABLE"]
    assert state.errors[0].fatal is False
    assert "No suitable visualization could be built for this result." in state.warnings


@pytest.mark.parametrize("where", ["context", "report"])
def test_unexpected_exception_becomes_a_structured_failure(
    where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "internal detail /etc/passwd"
    context_tool = FakeContextTool(error=RuntimeError(secret) if where == "context" else None)
    if where == "report":

        def broken(**kwargs: Any) -> None:
            raise KeyError(secret)

        monkeypatch.setattr(nodes, "build_report_data", broken)

    state = run_workflow(context_tool=context_tool)

    assert state.status == "failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.kind, state.fatal_error.code) == (
        "internal",
        "UNEXPECTED_NODE_FAILURE",
    )
    assert secret not in state.model_dump_json()
    assert state.visited_nodes[-1] == "handle_failure"


def test_blank_question_is_rejected_by_the_orchestrator() -> None:
    planner = ScriptedPlanner(REVENUE_BY_CATEGORY)

    state = run_workflow(planner=planner, question="   \n\t ")

    assert state.status == "failed"
    assert state.fatal_error is not None
    assert state.fatal_error.code == "INVALID_REQUEST"
    assert state.visited_nodes == ["orchestrator", "handle_failure"]
    assert planner.requests == []


# --- routing functions and topology ------------------------------------------------------------


def _state(**updates: Any) -> WorkflowState:
    return WorkflowState(
        workflow_id=DATASET_ID, user_id=USER_ID, dataset_id=DATASET_ID, user_question="q", **updates
    )


def test_validator_routing_table() -> None:
    valid = ValidationResult(valid=True, attempt=1)
    invalid = ValidationResult(valid=False, attempt=1)
    fatal = run_workflow(planner=ScriptedPlanner(BAD_PLAN)).fatal_error

    assert after_validator(_state(validation_result=valid)) == "analysis_executor"
    assert after_validator(_state(validation_result=invalid)) == "analysis_planner"
    assert after_validator(_state(validation_result=invalid, fatal_error=fatal)) == "handle_failure"
    assert after_validator(_state(validation_result=valid, fatal_error=fatal)) == "handle_failure"


def test_other_routing_functions() -> None:
    assert after_orchestrator(_state(route="analysis")) == "dataset_context"
    assert after_orchestrator(_state()) == "handle_failure"  # no route chosen
    assert after_executor(_state()) == "handle_failure"  # no result


def test_compiled_topology() -> None:
    edges = {(e.source, e.target) for e in build_analysis_graph().get_graph().edges}

    assert ("__start__", "orchestrator") in edges
    assert ("analysis_validator", "analysis_executor") in edges
    assert ("analysis_validator", "analysis_planner") in edges
    assert ("analysis_validator", "handle_failure") in edges
    assert ("visualization_planner", "report_preparation") in edges
    assert ("analysis_planner", "analysis_planner") in edges  # repair of an unusable answer
    assert ("report_preparation", "report_narrative") in edges
    assert ("report_narrative", "complete") in edges
    assert ("complete", "__end__") in edges
    assert ("handle_failure", "__end__") in edges
    # There is no path into the executor except from the validator.
    assert {s for s, t in edges if t == "analysis_executor"} == {"analysis_validator"}


def test_executor_refuses_to_run_without_a_valid_plan() -> None:
    """Defence in depth behind the routing: calling the node directly still refuses."""
    executor = FakeExecutionTool()
    context = _workflow_context(executor)
    state = _state(
        dataset_context=sales_context(),
        analysis_plan=AnalysisPlan.model_validate(REVENUE_BY_CATEGORY),
        validation_result=ValidationResult(valid=False, attempt=1),
    )

    update = nodes.analysis_executor(state, runtime=Runtime(context=context))

    assert update["fatal_error"].code == "UNEXPECTED_NODE_FAILURE"
    assert executor.calls == []


def _workflow_context(executor: FakeExecutionTool) -> nodes.WorkflowContext:
    from tests.agent_fakes import schema_validator

    return nodes.WorkflowContext(
        dataset_context_tool=FakeContextTool(),
        execution_tool=executor,
        planner=ScriptedPlanner(REVENUE_BY_CATEGORY),
        validate_plan=schema_validator,
    )


def test_checkpointer_with_allowlisted_serializer(caplog: pytest.LogCaptureFixture) -> None:
    """In-process checkpointing works and revives only our own, allowlisted state types."""
    graph = build_analysis_graph(InMemorySaver(serde=checkpoint_serializer()))
    config: RunnableConfig = {
        "configurable": {"thread_id": "t-1"},
        "recursion_limit": graph_module.RECURSION_LIMIT,
    }

    with caplog.at_level(logging.WARNING):
        graph.invoke(_state(), context=_workflow_context(FakeExecutionTool()), config=config)
        history = list(graph.get_state_history(config))

    assert len(history) > 5
    assert "unregistered type" not in caplog.text
    assert {"WorkflowState", "AnalysisPlan", "VisualizationSpec"} <= {
        t.__name__ for t in state_types()
    }
