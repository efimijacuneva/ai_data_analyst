"""The two hooks background jobs add to the graph (no LangGraph rewrite): the stop check
before every node (cancellation, soft time limit) and the job type's allowed routes.
Offline: fake tools and the scripted provider."""

import logging
import uuid
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.agents.nodes import TERMINAL_NODES, WorkflowInterruption
from app.agents.outcome import INTERNAL_CODE, workflow_failure, workflow_outcome
from app.agents.state import WorkflowState
from app.llm.providers.fake import FakeLLMProvider
from tests.agent_fakes import (
    GOOD_NARRATIVE,
    REVENUE_BY_CATEGORY,
    ROUTE_ANALYSIS,
    FakeExecutionTool,
    plan_reply,
    run_llm_workflow,
    run_workflow,
)
from tests.conftest import make_settings

CANCELLED = WorkflowInterruption(code="JOB_CANCELLED", message="The job was cancelled.")


def provider() -> FakeLLMProvider:
    return FakeLLMProvider(
        script={
            "route": [ROUTE_ANALYSIS],
            "plan": [plan_reply(REVENUE_BY_CATEGORY)],
            "report": [GOOD_NARRATIVE],
        }
    )


class StopAfter:
    """Requests a stop once ``nodes`` nodes have started."""

    def __init__(self, nodes: int, interruption: WorkflowInterruption = CANCELLED) -> None:
        self.remaining, self.interruption, self.checks = nodes, interruption, 0

    def __call__(self) -> WorkflowInterruption | None:
        self.checks += 1
        self.remaining -= 1
        return self.interruption if self.remaining < 0 else None


def test_a_stop_before_the_first_node_runs_nothing() -> None:
    execution = FakeExecutionTool()

    state = run_workflow(execution_tool=execution, stop_check=StopAfter(0))

    assert state.status == "failed"
    assert state.fatal_error is not None
    assert (state.fatal_error.kind, state.fatal_error.code, state.fatal_error.node) == (
        "interrupted", "JOB_CANCELLED", "orchestrator",
    )  # fmt: skip
    assert state.visited_nodes == ["orchestrator", "handle_failure"]
    assert execution.calls == []


def test_a_stop_mid_run_skips_the_remaining_bodies_once() -> None:
    execution = FakeExecutionTool()
    # orchestrator, dataset_context, planner, validator, executor, visualization run;
    # the stop is seen at report_preparation (reached through an unconditional edge)
    state = run_llm_workflow(provider(), execution_tool=execution, stop_check=StopAfter(6))

    assert execution.calls  # the query ran before the stop
    assert state.fatal_error is not None
    assert (state.fatal_error.code, state.fatal_error.node) == (
        "JOB_CANCELLED", "report_preparation",
    )  # fmt: skip
    assert state.report_data is None
    assert [e.code for e in state.errors] == ["JOB_CANCELLED"]  # recorded once
    assert state.visited_nodes[-2:] == ["report_preparation", "handle_failure"]


def test_terminal_nodes_always_run() -> None:
    assert {"complete", "handle_failure"} == TERMINAL_NODES
    check = StopAfter(0)

    run_workflow(stop_check=check)

    assert check.checks == 1  # orchestrator only; handle_failure is never asked


def test_a_broken_stop_check_never_stops_or_fails_the_workflow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> WorkflowInterruption | None:
        raise ConnectionError("database down")

    with caplog.at_level(logging.WARNING):
        state = run_workflow(stop_check=broken)

    assert state.status == "succeeded"
    assert "workflow_stop_check_failed" in caplog.text


def test_the_default_context_never_stops() -> None:
    assert run_workflow().status == "succeeded"


@pytest.mark.parametrize(("allowed", "intent"), [(frozenset({"ml"}), "analysis")])
def test_a_route_the_job_type_does_not_allow_fails_before_any_data_access(
    allowed: Any, intent: str
) -> None:
    execution = FakeExecutionTool()

    state = run_llm_workflow(provider(), execution_tool=execution, allowed_routes=allowed)

    assert state.fatal_error is not None
    assert (state.fatal_error.code, state.intent, state.route) == (
        "JOB_TYPE_MISMATCH", intent, None,
    )  # fmt: skip
    assert [i.code for i in state.fatal_error.details] == ["route_not_allowed"]
    assert state.visited_nodes == ["orchestrator", "handle_failure"]
    assert execution.calls == []


def test_the_workflow_id_can_be_supplied() -> None:
    from app.agents.nodes import WorkflowContext
    from app.agents.workflow import AnalysisWorkflow
    from tests.agent_fakes import (
        DATASET_ID,
        USER_ID,
        FakeContextTool,
        ScriptedPlanner,
        schema_validator,
    )

    workflow_id = uuid.uuid4()
    context = WorkflowContext(
        dataset_context_tool=FakeContextTool(),
        execution_tool=FakeExecutionTool(),
        planner=ScriptedPlanner(REVENUE_BY_CATEGORY),
        validate_plan=schema_validator,
    )

    state = AnalysisWorkflow(context).run(
        owner_id=USER_ID, dataset_id=DATASET_ID, question="q", workflow_id=workflow_id
    )

    assert state.workflow_id == workflow_id


# --- the published outcome ------------------------------------------------------------------------


def test_outcomes_publish_the_result_or_a_bounded_failure() -> None:
    success = workflow_outcome(run_llm_workflow(provider()))
    assert success.result is not None
    assert success.failure is None

    stopped = workflow_outcome(run_workflow(stop_check=StopAfter(0)))
    assert stopped.failure is not None
    assert (stopped.failure.kind, stopped.failure.node) == ("interrupted", "orchestrator")


def test_a_failure_without_an_error_is_reported_as_internal() -> None:
    state = WorkflowState(
        workflow_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        dataset_id=uuid.uuid4(),
        user_question="q",
        status="failed",
    )

    failure = workflow_failure(state)

    assert (failure.kind, failure.code, failure.steps) == ("internal", INTERNAL_CODE, [])


# --- settings -------------------------------------------------------------------------------------


def test_job_settings_defaults() -> None:
    settings = make_settings()

    assert settings.celery_broker_url is None
    assert (settings.celery_task_soft_time_limit, settings.celery_task_time_limit) == (1200, 1500)
    assert (settings.celery_task_max_retries, settings.celery_worker_concurrency) == (2, 2)
    assert settings.job_queue_timeout_seconds == 3600


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"celery_task_soft_time_limit": 600, "celery_task_time_limit": 600}, "greater than"),
        ({"celery_task_soft_time_limit": 100, "ml_train_timeout_seconds": 120}, "exceed"),
        ({"celery_task_max_retries": 6}, "less than or equal"),
    ],
)
def test_job_settings_are_validated(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**overrides)


def test_the_broker_url_is_a_secret() -> None:
    settings = make_settings(celery_broker_url="redis://:hunter2-broker@redis:6379/0")

    assert isinstance(settings.celery_broker_url, SecretStr)
    assert "hunter2-broker" not in repr(settings)
    assert make_settings(celery_broker_url=" ").celery_broker_url is None
