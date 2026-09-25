"""Graph nodes. Each has one responsibility and returns a partial state update.

Where language models will plug in (Phase 6) is marked; everything else is
deterministic. Nodes never touch SQL, DuckDB, Parquet or storage: they use the typed
tools in ``WorkflowContext`` (see tools.py).

Every node runs inside ``_node`` which records a StepRecord, logs safe metadata only,
and turns unexpected exceptions into a structured internal error, so the graph can
always route to a well-defined terminal state.
"""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.agents.models import ErrorKind, PlanIssueModel, StepRecord, ValidationResult, WorkflowError
from app.agents.planner import Planner, PlanningError, PlanningRequest
from app.agents.report import build_report_data
from app.agents.state import WorkflowState
from app.agents.tools import (
    AnalysisExecutionInput,
    AnalysisExecutionTool,
    DatasetContextInput,
    DatasetContextTool,
)
from app.agents.visualization import VisualizationError, plan_visualization
from app.core.errors import AppError, NotFoundError
from app.services.analysis.errors import InvalidPlanError, PlanIssue
from app.services.analysis.plan import AnalysisPlan

logger = logging.getLogger(__name__)

Update = dict[str, Any]
PlanValidator = Callable[[AnalysisPlan, list[dict[str, str]]], list[PlanIssue]]


@dataclass(frozen=True)
class WorkflowContext:
    """Per-request dependencies (LangGraph runtime context). Tools are owner-bound."""

    dataset_context_tool: DatasetContextTool
    execution_tool: AnalysisExecutionTool
    planner: Planner
    validate_plan: PlanValidator
    max_planning_attempts: int = 1
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)


# --- node wrapper -------------------------------------------------------------------------


NodeBody = Callable[[WorkflowState, WorkflowContext], Update]


class GraphNode(Protocol):
    """LangGraph node signature: state positional, runtime keyword-only."""

    __name__: str

    def __call__(self, state: WorkflowState, *, runtime: Runtime[WorkflowContext]) -> Update: ...


def _node(name: str) -> Callable[[NodeBody], GraphNode]:
    def decorate(body: NodeBody) -> GraphNode:
        def run(state: WorkflowState, *, runtime: Runtime[WorkflowContext]) -> Update:
            started = time.perf_counter()
            try:
                update = body(state, runtime.context)
            except Exception as exc:  # the graph must always reach a defined end state
                logger.error(
                    "workflow_node_failed",
                    extra={
                        "workflow_id": str(state.workflow_id),
                        "node": name,
                        "error_type": type(exc).__name__,
                    },
                )
                error = WorkflowError(
                    kind="internal",
                    code="UNEXPECTED_NODE_FAILURE",
                    message="An unexpected error occurred in the analysis workflow.",
                    node=name,
                )
                update = {"fatal_error": error, "errors": [error]}
            status: Literal["ok", "error"] = (
                "error" if update.get("fatal_error") is not None else "ok"
            )
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.info(
                "workflow_node_completed",
                extra={
                    "workflow_id": str(state.workflow_id),
                    "dataset_id": str(state.dataset_id),
                    "node": name,
                    "status": status,
                    "duration_ms": duration_ms,
                },
            )
            return {
                **update,
                "current_step": name,
                "steps": [StepRecord(node=name, status=status, duration_ms=duration_ms)],
            }

        run.__name__ = name
        return run

    return decorate


def _fail(
    node: str,
    kind: ErrorKind,
    code: str,
    message: str,
    http_status: int,
    issues: Iterable[PlanIssue | PlanIssueModel] = (),
) -> Update:
    error = WorkflowError(
        kind=kind,
        code=code,
        message=message,
        node=node,
        http_status=http_status,
        details=[PlanIssueModel(path=i.path, code=i.code, message=i.message) for i in issues],
    )
    return {"fatal_error": error, "errors": [error]}


def _from_app_error(node: str, kind: ErrorKind, exc: AppError) -> Update:
    return _fail(node, kind, exc.code, exc.message, int(exc.status_code))


# --- 1. orchestrator ------------------------------------------------------------------------


@_node("orchestrator")
def orchestrator(state: WorkflowState, context: WorkflowContext) -> Update:
    """Check the request and choose the workflow path.

    Phase 5 has one path ("analysis"). Phase 6 adds an LLM intent classifier here, and
    Phase 7 the "ml" route; the rest of the graph is unaffected.
    """
    if not state.user_question.strip():
        return _fail("orchestrator", "request", "INVALID_REQUEST", "The question is empty.", 422)
    return {"route": "analysis"}


# --- 2. dataset context ----------------------------------------------------------------------


@_node("dataset_context")
def dataset_context(state: WorkflowState, context: WorkflowContext) -> Update:
    """Load bounded, owner-scoped metadata (schema + profile summary) for planning."""
    try:
        ctx = context.dataset_context_tool(
            DatasetContextInput(dataset_id=state.dataset_id, version_id=state.dataset_version_id)
        )
    except NotFoundError as exc:  # missing or another user's: indistinguishable (404)
        return _from_app_error("dataset_context", "not_found", exc)
    warnings = (
        []
        if ctx.profile_available
        else ["No profile is available for this version; planning uses column types only."]
    )
    return {"dataset_context": ctx, "warnings": warnings}


# --- 3. analysis planner ---------------------------------------------------------------------


@_node("analysis_planner")
def analysis_planner(state: WorkflowState, context: WorkflowContext) -> Update:
    """Question + context -> AnalysisPlan. *** The Phase 6 LLM call happens here. ***"""
    assert state.dataset_context is not None  # noqa: S101 - guaranteed by routing
    attempt = state.planning_attempts + 1
    feedback = tuple(state.validation_result.issues) if state.validation_result else ()
    request = PlanningRequest(
        question=state.user_question,
        context=state.dataset_context,
        attempt=attempt,
        feedback=feedback,
    )
    base: Update = {"planning_attempts": attempt, "planner_name": context.planner.name}
    try:
        produced: object = context.planner.create_plan(request)
    except PlanningError as exc:
        return {
            **base,
            **_fail("analysis_planner", "planning", exc.code, str(exc) or exc.message, 422),
        }
    except ValidationError as exc:  # structurally invalid plan (e.g. malformed LLM JSON)
        return {
            **base,
            **_fail(
                "analysis_planner",
                "validation",
                "INVALID_ANALYSIS_PLAN",
                "The planner produced a structurally invalid plan.",
                422,
                _pydantic_issues(exc),
            ),
        }
    if not isinstance(produced, AnalysisPlan):
        # e.g. a planner (or a manipulated model) returning SQL text or a dict.
        return {
            **base,
            **_fail(
                "analysis_planner",
                "validation",
                "PLAN_NOT_STRUCTURED",
                "The planner must return an AnalysisPlan.",
                422,
            ),
        }
    return {**base, "analysis_plan": produced, "validation_result": None}


# --- 4. analysis validator -------------------------------------------------------------------


@_node("analysis_validator")
def analysis_validator(state: WorkflowState, context: WorkflowContext) -> Update:
    """Re-validate structure, then validate against the version's real schema."""
    assert state.analysis_plan is not None  # noqa: S101 - guaranteed by routing
    assert state.dataset_context is not None  # noqa: S101
    try:
        # Round-trip: catches plans built without validation (model_construct) or mutated.
        plan = AnalysisPlan.model_validate(state.analysis_plan.model_dump(mode="json"))
        issues = [
            PlanIssueModel(path=i.path, code=i.code, message=i.message)
            for i in context.validate_plan(plan, state.dataset_context.column_schema())
        ]
    except ValidationError as exc:
        plan, issues = state.analysis_plan, _pydantic_issues(exc)

    result = ValidationResult(valid=not issues, issues=issues, attempt=state.planning_attempts)
    if result.valid:
        return {"validation_result": result, "analysis_plan": plan}
    if state.planning_attempts < context.max_planning_attempts:
        # Bounded repair loop: back to the planner with the issues as feedback.
        return {
            "validation_result": result,
            "warnings": [f"Plan attempt {state.planning_attempts} was invalid; re-planning."],
        }
    return {
        "validation_result": result,
        **_fail(
            "analysis_validator",
            "validation",
            "INVALID_ANALYSIS_PLAN",
            "The analysis plan is not valid for this dataset.",
            422,
            issues,
        ),
    }


# --- 5. analysis executor --------------------------------------------------------------------


@_node("analysis_executor")
def analysis_executor(state: WorkflowState, context: WorkflowContext) -> Update:
    """Run the validated plan through the Phase 4 AnalysisEngine (the only data access)."""
    validation = state.validation_result
    if (
        validation is None
        or not validation.valid
        or state.analysis_plan is None
        or state.dataset_context is None
    ):
        # Defence in depth: routing must never get here without a valid plan.
        raise RuntimeError("executor reached without a validated plan")
    try:
        result = context.execution_tool(
            AnalysisExecutionInput(
                dataset_id=state.dataset_context.dataset_id,
                version_id=state.dataset_context.version_id,  # pinned: what was validated
                plan=state.analysis_plan,
            )
        )
    except InvalidPlanError as exc:  # the engine's own, independent validation
        return _fail("analysis_executor", "validation", exc.code, exc.message, 422, exc.issues)
    except NotFoundError as exc:
        return _from_app_error("analysis_executor", "not_found", exc)
    except AppError as exc:  # RESULT_TOO_LARGE, QUERY_TIMEOUT, STORAGE_UNAVAILABLE, ...
        return _from_app_error("analysis_executor", "execution", exc)
    warnings = ["The result was cut to the plan's limit (top-N)."] if result.truncated else []
    return {"analysis_result": result, "warnings": warnings}


# --- 6. visualization planner -----------------------------------------------------------------


@_node("visualization_planner")
def visualization_planner(state: WorkflowState, context: WorkflowContext) -> Update:
    """Pick a validated chart spec. Non-fatal: the computed answer stands without a chart."""
    assert state.analysis_plan is not None  # noqa: S101 - guaranteed by routing
    assert state.analysis_result is not None  # noqa: S101
    try:
        return {
            "visualization_spec": plan_visualization(state.analysis_plan, state.analysis_result)
        }
    except (VisualizationError, ValidationError):
        error = WorkflowError(
            kind="visualization",
            code="VISUALIZATION_UNAVAILABLE",
            message="No suitable visualization could be built for this result.",
            node="visualization_planner",
            fatal=False,
            http_status=200,
        )
        return {"visualization_spec": None, "errors": [error], "warnings": [error.message]}


# --- 7. report preparation --------------------------------------------------------------------


@_node("report_preparation")
def report_preparation(state: WorkflowState, context: WorkflowContext) -> Update:
    """Assemble fact-only report data. *** Phase 6 adds the LLM narrative after this. ***"""
    assert state.dataset_context is not None  # noqa: S101 - guaranteed by routing
    assert state.analysis_plan is not None  # noqa: S101
    assert state.analysis_result is not None  # noqa: S101
    report = build_report_data(
        question=state.user_question,
        context=state.dataset_context,
        plan=state.analysis_plan,
        result=state.analysis_result,
        visualization=state.visualization_spec,
        warnings=state.warnings,
        workflow_id=state.workflow_id,
        request_id=state.request_id,
        planner=state.planner_name or "unknown",
        steps=state.steps,
        generated_at=context.clock(),
    )
    return {"report_data": report}


# --- terminal nodes ---------------------------------------------------------------------------

_FAILURE_STATUS = {
    "request": "failed",
    "not_found": "failed",
    "planning": "planning_failed",
    "validation": "validation_failed",
    "execution": "execution_failed",
    "visualization": "failed",
    "internal": "failed",
}


@_node("complete")
def complete(state: WorkflowState, context: WorkflowContext) -> Update:
    return {"status": "succeeded"}


@_node("handle_failure")
def handle_failure(state: WorkflowState, context: WorkflowContext) -> Update:
    """Single failure exit: the final status says exactly which kind of failure it was."""
    error = state.fatal_error
    return {"status": _FAILURE_STATUS[error.kind] if error else "failed"}


def _pydantic_issues(exc: ValidationError) -> list[PlanIssueModel]:
    # Only location, type and message: never the offending input value.
    return [
        PlanIssueModel(
            path=".".join(str(part) for part in err["loc"]) or "plan",
            code=str(err["type"]),
            message=str(err["msg"]),
        )
        for err in exc.errors(include_input=False)
    ][:20]
