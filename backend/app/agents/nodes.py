"""Graph nodes. Each has one responsibility and returns a partial state update.

Three nodes use a language model, always through a protocol from ``WorkflowContext``
(never a concrete provider): the orchestrator (``IntentRouter``), the analysis
planner (``Planner``) and the report narrative (``ReportWriter``). Everything else is
deterministic. Nodes never touch SQL, DuckDB, Parquet or storage: they use the typed
tools in ``WorkflowContext`` (see tools.py).

Every node runs inside ``_node`` which records a StepRecord and the node's LLM call
records, logs safe metadata only, and turns unexpected exceptions into a structured
internal error, so the graph can always route to a well-defined terminal state.
"""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.agents.models import ErrorKind, PlanIssueModel, StepRecord, ValidationResult, WorkflowError
from app.agents.narrative import (
    FactOnlyReportWriter,
    NarrativeGroundingError,
    ReportWriter,
    fact_only_narrative,
)
from app.agents.planner import Planner, PlanningError, PlanningRequest, UnsupportedRequestError
from app.agents.report import GroundingIssue, ReportData, build_report_data
from app.agents.routing import IntentRouter, StaticIntentRouter
from app.agents.state import Route, WorkflowState
from app.agents.tools import (
    AnalysisExecutionInput,
    AnalysisExecutionTool,
    DatasetContextInput,
    DatasetContextTool,
)
from app.agents.visualization import VisualizationError, plan_visualization
from app.core.errors import AppError, NotFoundError
from app.llm.errors import LLMError, LLMOutputError, LLMProviderError
from app.llm.structured import LLMCallRecorder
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
    router: IntentRouter = field(default_factory=StaticIntentRouter)
    report_writer: ReportWriter = field(default_factory=FactOnlyReportWriter)
    # Shared with the LLM components above; drained into the state after every node.
    llm_calls: LLMCallRecorder = field(default_factory=LLMCallRecorder)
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
            llm_calls = runtime.context.llm_calls.drain()
            if llm_calls:
                update = {**update, "llm_calls": llm_calls}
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


def _from_llm_error(node: str, exc: LLMError) -> Update:
    """Provider failures keep their HTTP status (503/504/502); answers the model gave
    but that are unusable (refusal, malformed, invalid) are request-level (422)."""
    kind: ErrorKind = "provider" if isinstance(exc, LLMProviderError) else "planning"
    issues = exc.issues if isinstance(exc, LLMOutputError) else []
    return _fail(node, kind, exc.code, exc.message, int(exc.status_code), _issue_models(issues))


def _issue_models(issues: Iterable[dict[str, str]]) -> list[PlanIssueModel]:
    return [
        PlanIssueModel(path=i.get("path") or "plan", code=i["code"], message=i["message"])
        for i in issues
    ]


# --- 1. orchestrator ------------------------------------------------------------------------

# Intent -> route. The graph owns this table: a model can only pick an intent from the
# RouteDecision allowlist, and an intent without a route here fails closed.
ROUTES: dict[str, Route] = {"analysis": "analysis"}  # Phase 7 adds "ml"


@_node("orchestrator")
def orchestrator(state: WorkflowState, context: WorkflowContext) -> Update:
    """Check the request and choose the workflow path (LLM intent routing, Phase 6)."""
    if not state.user_question.strip():
        return _fail("orchestrator", "request", "INVALID_REQUEST", "The question is empty.", 422)
    try:
        decision = context.router.route(state.user_question)
    except LLMProviderError as exc:
        return _from_llm_error("orchestrator", exc)
    except LLMError:  # malformed, invalid or refused classification: fail closed
        return _fail(
            "orchestrator",
            "planning",
            "INTENT_NOT_RECOGNIZED",
            "The request could not be classified as a supported analysis.",
            422,
        )
    route = ROUTES.get(decision.intent)
    if route is None:
        unsupported = PlanIssueModel(
            path="question", code="unsupported_intent", message=decision.reason
        )
        return {
            "intent": decision.intent,
            **_fail(
                "orchestrator",
                "planning",
                UnsupportedRequestError.code,
                UnsupportedRequestError.message,
                422,
                [unsupported],
            ),
        }
    return {"intent": decision.intent, "route": route}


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
    """Question + context -> AnalysisPlan (the LLM planning call happens here).

    An unusable answer (malformed JSON, schema violation, oversized) is repairable like
    an invalid plan: while attempts remain, the planner runs again with the issues.
    """
    assert state.dataset_context is not None  # noqa: S101 - guaranteed by routing
    attempt = state.planning_attempts + 1
    rejected = state.validation_result is not None and not state.validation_result.valid
    request = PlanningRequest(
        question=state.user_question,
        context=state.dataset_context,
        attempt=attempt,
        feedback=tuple(state.validation_result.issues) if state.validation_result else (),
        previous_plan=state.analysis_plan if rejected else None,
    )
    base: Update = {"planning_attempts": attempt, "planner_name": context.planner.name}
    try:
        produced: object = context.planner.create_plan(request)
    except UnsupportedRequestError as exc:
        reason = (
            [PlanIssueModel(path="question", code="cannot_plan", message=exc.reason)]
            if exc.reason
            else []
        )
        return {
            **base,
            **_fail("analysis_planner", "planning", exc.code, str(exc), 422, reason),
        }
    except PlanningError as exc:
        return {
            **base,
            **_fail("analysis_planner", "planning", exc.code, str(exc) or exc.message, 422),
        }
    except LLMOutputError as exc:  # the model answered, but not with a usable plan
        return {
            **base,
            "analysis_plan": None,
            **_rejected_attempt(
                "analysis_planner",
                context,
                attempt,
                exc.code,
                exc.message,
                _issue_models(exc.issues),
            ),
        }
    except LLMError as exc:  # provider failure or refusal: not repairable by re-asking
        return {**base, **_from_llm_error("analysis_planner", exc)}
    except ValidationError as exc:  # structurally invalid plan (non-LLM planners)
        return {
            **base,
            "analysis_plan": None,
            **_rejected_attempt(
                "analysis_planner",
                context,
                attempt,
                "INVALID_ANALYSIS_PLAN",
                "The planner produced a structurally invalid plan.",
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


def _rejected_attempt(
    node: str,
    context: WorkflowContext,
    attempt: int,
    code: str,
    message: str,
    issues: list[PlanIssueModel],
) -> Update:
    """Bounded repair: another planning round while attempts remain, else a final error."""
    result = ValidationResult(valid=False, issues=issues, attempt=attempt)
    if attempt < context.max_planning_attempts:
        return {
            "validation_result": result,
            "warnings": [f"Plan attempt {attempt} was invalid; re-planning."],
        }
    if attempt > 1:
        code = "PLANNING_ATTEMPTS_EXHAUSTED"
        message = f"No valid analysis plan was produced in {attempt} attempts."
    return {"validation_result": result, **_fail(node, "validation", code, message, 422, issues)}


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

    if not issues:
        result = ValidationResult(valid=True, attempt=state.planning_attempts)
        return {"validation_result": result, "analysis_plan": plan}
    # Bounded repair loop: back to the planner with the plan and its issues as feedback.
    return _rejected_attempt(
        "analysis_validator",
        context,
        state.planning_attempts,
        "INVALID_ANALYSIS_PLAN",
        "The analysis plan is not valid for this dataset.",
        issues,
    )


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
    """Assemble the deterministic report data (facts only; the narrative comes next)."""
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


# --- 8. report narrative ---------------------------------------------------------------------

NARRATIVE_FALLBACK_WARNING = (
    "The generated narrative could not be verified against the results; "
    "a fact-only summary is shown instead."
)


@_node("report_narrative")
def report_narrative(state: WorkflowState, context: WorkflowContext) -> Update:
    """Grounded narrative from the report facts. Non-fatal: falls back to fact-only text."""
    assert state.report_data is not None  # noqa: S101 - guaranteed by routing
    report = state.report_data
    try:
        narrative = context.report_writer.write(report)
    except NarrativeGroundingError as exc:
        return _narrative_fallback(report, exc.code, exc.issues, exc.attempts)
    except LLMError as exc:  # provider failure, refusal, malformed/invalid answer
        return _narrative_fallback(report, exc.code, [], 0)
    return {"report_data": report.model_copy(update={"narrative": narrative})}


def _narrative_fallback(
    report: ReportData, code: str, issues: list[GroundingIssue], attempts: int
) -> Update:
    error = WorkflowError(
        kind="report",
        code=code,
        message=NARRATIVE_FALLBACK_WARNING,
        node="report_narrative",
        fatal=False,
        http_status=200,
    )
    narrative = fact_only_narrative(report, rejected=issues, llm_attempts=attempts)
    return {
        "report_data": report.model_copy(
            update={"narrative": narrative, "warnings": [*report.warnings, error.message]}
        ),
        "errors": [error],
        "warnings": [error.message],
    }


# --- terminal nodes ---------------------------------------------------------------------------

_FAILURE_STATUS = {
    "request": "failed",
    "not_found": "failed",
    "provider": "failed",
    "planning": "planning_failed",
    "validation": "validation_failed",
    "execution": "execution_failed",
    "visualization": "failed",
    "report": "failed",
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
