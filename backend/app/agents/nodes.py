"""Graph nodes. Each has one responsibility and returns a partial state update.

Four nodes use a language model, always through a protocol from ``WorkflowContext``
(never a concrete provider): the orchestrator (``IntentRouter``), the analysis planner
(``Planner``), the ML planner (``MLPlanner``) and the report narrative
(``ReportWriter``). Everything else is deterministic. Nodes never touch SQL, DuckDB,
Parquet, scikit-learn, MLflow or storage: they use the typed, owner-bound tools in
``WorkflowContext`` (see tools.py).

Every node runs inside ``_node`` which records a StepRecord and the node's LLM call
records, logs safe metadata only, reports start/end to the workflow trace (metadata only,
failures swallowed), and turns unexpected exceptions into a structured internal error,
so the graph can always route to a well-defined terminal state. Before each node it also
asks the context whether the run must stop (a background job that was cancelled or ran
past its deadline): the node body is then skipped and the graph ends through
handle_failure. Nothing is interrupted mid-node.
"""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.agents.analysis_notes import result_notes
from app.agents.ml_planner import MLPlanner, MLPlanningRequest
from app.agents.models import (
    DatasetContext,
    ErrorKind,
    PlanIssueModel,
    StepRecord,
    ValidationResult,
    WorkflowError,
)
from app.agents.narrative import (
    FactOnlyReportWriter,
    NarrativeRejectedError,
    ReportWriter,
    fact_only_narrative,
)
from app.agents.observation import observe_node_end, observe_node_start
from app.agents.plan_rules import exclude_missing_group_keys, missing_group_note
from app.agents.planner import Planner, PlanningError, PlanningRequest, UnsupportedRequestError
from app.agents.report import (
    GroundingIssue,
    OutputIssue,
    ReportData,
    build_ml_report_data,
    build_report_data,
)
from app.agents.routing import IntentRouter, StaticIntentRouter
from app.agents.state import Route, WorkflowState
from app.agents.tools import (
    AnalysisExecutionInput,
    AnalysisExecutionTool,
    DatasetContextInput,
    DatasetContextTool,
    MLTrainingInput,
    MLTrainingTool,
)
from app.agents.visualization import (
    VisualizationError,
    plan_ml_visualizations,
    plan_visualization,
)
from app.core.errors import AppError, NotFoundError
from app.llm.errors import LLMError, LLMOutputError, LLMProviderError, LLMRefusalError
from app.llm.structured import LLMCallRecorder
from app.observability.base import NOOP_TRACE, NOOP_TRACER, Tracer, WorkflowTrace
from app.services.analysis.errors import InvalidPlanError, PlanIssue
from app.services.analysis.plan import AnalysisPlan
from app.services.ml.errors import InvalidMLPlanError, MLDataError
from app.services.ml.plan import MLPlan
from app.services.ml.validation import MLColumn, MLLimits, validate_ml_plan

logger = logging.getLogger(__name__)

Update = dict[str, Any]
PlanValidator = Callable[[AnalysisPlan, list[dict[str, str]]], list[PlanIssue]]
# Defaults = the ML_* settings defaults; the workflow wiring passes the configured ones.
DEFAULT_ML_LIMITS = MLLimits(max_features=50, max_candidates=3, max_categories=50, max_classes=20)


@dataclass(frozen=True)
class WorkflowInterruption:
    """Why a run must stop at the next node boundary (set by the job runner)."""

    code: str  # JOB_CANCELLED, JOB_TIMED_OUT
    message: str


StopCheck = Callable[[], WorkflowInterruption | None]
ALL_ROUTES: frozenset[Route] = frozenset({"analysis", "ml"})
# Terminal nodes always run, so a stopped workflow still reaches a defined end state.
TERMINAL_NODES = frozenset({"complete", "handle_failure"})


def _never_stop() -> WorkflowInterruption | None:
    return None


@dataclass(frozen=True)
class WorkflowContext:
    """Per-request dependencies (LangGraph runtime context). Tools are owner-bound."""

    dataset_context_tool: DatasetContextTool
    execution_tool: AnalysisExecutionTool
    planner: Planner
    validate_plan: PlanValidator
    max_planning_attempts: int = 1
    router: IntentRouter = field(default_factory=StaticIntentRouter)
    # ML route. Without them the route fails with ML_UNAVAILABLE.
    ml_planner: MLPlanner | None = None
    ml_training_tool: MLTrainingTool | None = None
    ml_limits: MLLimits = DEFAULT_ML_LIMITS
    # Observability: the process tracer, and this run's trace (set by
    # AnalysisWorkflow.run). Both default to no-ops.
    tracer: Tracer = NOOP_TRACER
    trace: WorkflowTrace = NOOP_TRACE
    report_writer: ReportWriter = field(default_factory=FactOnlyReportWriter)
    # Shared with the LLM components above; drained into the state after every node.
    llm_calls: LLMCallRecorder = field(default_factory=LLMCallRecorder)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # Background jobs: the routes the submitted job type allows (an analysis job can never
    # start ML training), and the cancellation/deadline check run before every node.
    allowed_routes: frozenset[Route] = ALL_ROUTES
    stop_check: StopCheck = _never_stop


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
            observe_node_start(runtime.context.trace, name, state)
            interruption = None if name in TERMINAL_NODES else _interruption(runtime.context)
            try:
                update = (
                    _interrupted(name, state, interruption)
                    if interruption is not None
                    else body(state, runtime.context)
                )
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
            observe_node_end(runtime.context.trace, name, update, status)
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


def _interruption(context: WorkflowContext) -> WorkflowInterruption | None:
    try:
        return context.stop_check()
    except Exception as exc:  # a broken check must not stop (or crash) the workflow
        logger.warning("workflow_stop_check_failed", extra={"error_type": type(exc).__name__})
        return None


def _interrupted(name: str, state: WorkflowState, interruption: WorkflowInterruption) -> Update:
    """Skip the node body. The first skipped node records the error; later ones (on an
    unconditional edge) only keep it, so the graph reaches handle_failure."""
    logger.info(
        "workflow_interrupted",
        extra={"workflow_id": str(state.workflow_id), "node": name, "code": interruption.code},
    )
    if state.fatal_error is not None:
        return {"fatal_error": state.fatal_error}
    return _fail(name, "interrupted", interruption.code, interruption.message, 409)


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
ROUTES: dict[str, Route] = {"analysis": "analysis", "ml": "ml"}
JOB_TYPE_MISMATCH_CODE = "JOB_TYPE_MISMATCH"
JOB_TYPE_MISMATCH_MESSAGE = (
    "The question does not match the submitted job type (analysis questions need an "
    "analysis job, predictive questions an ml job)."
)


@_node("orchestrator")
def orchestrator(state: WorkflowState, context: WorkflowContext) -> Update:
    """Check the request and choose the workflow path (LLM intent routing)."""
    if not state.user_question.strip():
        return _fail("orchestrator", "request", "INVALID_REQUEST", "The question is empty.", 422)
    try:
        decision = context.router.route(state.user_question)
    except LLMProviderError as exc:
        return _from_llm_error("orchestrator", exc)
    except (LLMOutputError, LLMRefusalError):  # malformed, invalid or refused: fail closed
        return _fail(
            "orchestrator",
            "planning",
            "INTENT_NOT_RECOGNIZED",
            "The request could not be classified as a supported analysis.",
            422,
        )
    except LLMError as exc:  # not an answer (e.g. the account's daily LLM limit): its own code
        return _from_llm_error("orchestrator", exc)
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
    if route not in context.allowed_routes:
        # The router still classifies (and fails closed); the submitted job type only
        # narrows which route may run. A mismatch is the user's to fix, never a fallback.
        mismatch = PlanIssueModel(
            path="job_type",
            code="route_not_allowed",
            message=f"The question was classified as {route}, which this job type does not run.",
        )
        return {
            "intent": decision.intent,
            **_fail(
                "orchestrator",
                "request",
                JOB_TYPE_MISMATCH_CODE,
                JOB_TYPE_MISMATCH_MESSAGE,
                422,
                [mismatch],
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
    planner = context.planner
    return _plan(
        "analysis_planner",
        context,
        attempt,
        {"planning_attempts": attempt, "planner_name": planner.name},
        lambda: planner.create_plan(request),
        AnalysisPlan,
        "analysis_plan",
        "INVALID_ANALYSIS_PLAN",
    )


def _plan(
    node: str,
    context: WorkflowContext,
    attempt: int,
    base: Update,
    produce: Callable[[], object],
    expected: type,
    plan_field: str,
    invalid_code: str,
) -> Update:
    """One planning attempt, shared by the analysis and ML planners."""
    try:
        produced = produce()
    except UnsupportedRequestError as exc:
        reason = (
            [PlanIssueModel(path="question", code="cannot_plan", message=exc.reason)]
            if exc.reason
            else []
        )
        return {**base, **_fail(node, "planning", exc.code, str(exc), 422, reason)}
    except PlanningError as exc:
        return {**base, **_fail(node, "planning", exc.code, str(exc) or exc.message, 422)}
    except LLMOutputError as exc:  # the model answered, but not with a usable plan
        return {
            **base,
            plan_field: None,
            **_rejected_attempt(
                node, context, attempt, exc.code, exc.message, _issue_models(exc.issues)
            ),
        }
    except LLMError as exc:  # provider failure or refusal: not repairable by re-asking
        return {**base, **_from_llm_error(node, exc)}
    except ValidationError as exc:  # structurally invalid plan (non-LLM planners)
        return {
            **base,
            plan_field: None,
            **_rejected_attempt(
                node,
                context,
                attempt,
                invalid_code,
                "The planner produced a structurally invalid plan.",
                _pydantic_issues(exc),
            ),
        }
    if not isinstance(produced, expected):
        # e.g. a planner (or a manipulated model) returning SQL text, code or a dict.
        return {
            **base,
            **_fail(
                node,
                "validation",
                "PLAN_NOT_STRUCTURED",
                f"The planner must return an {expected.__name__}.",
                422,
            ),
        }
    return {**base, plan_field: produced, "validation_result": None}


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
    """Re-validate structure, then validate against the version's real schema.

    A valid plan then passes the answer rules (plan_rules.py); an adjusted plan is
    validated again and replaces the planner's plan only if it is valid too.
    """
    assert state.analysis_plan is not None  # noqa: S101 - guaranteed by routing
    assert state.dataset_context is not None  # noqa: S101
    schema = state.dataset_context.column_schema()
    try:
        # Round-trip: catches plans built without validation (model_construct) or mutated.
        plan = AnalysisPlan.model_validate(state.analysis_plan.model_dump(mode="json"))
        issues = [
            PlanIssueModel(path=i.path, code=i.code, message=i.message)
            for i in context.validate_plan(plan, schema)
        ]
    except ValidationError as exc:
        plan, issues = state.analysis_plan, _pydantic_issues(exc)

    if not issues:
        adjusted = exclude_missing_group_keys(plan)
        if adjusted != plan and context.validate_plan(adjusted, schema):
            adjusted = plan  # e.g. over the operation limit: run as planned
        result = ValidationResult(valid=True, attempt=state.planning_attempts)
        # The note describes the plan that runs, whoever wrote its filter (rule or planner).
        warnings = missing_group_note(adjusted)
        return {"validation_result": result, "analysis_plan": adjusted, "warnings": warnings}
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
    """Run the validated plan through the AnalysisEngine (the only data access)."""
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
    # Deterministic notes on computed measures and correlations (zero baselines, few pairs...).
    warnings += result_notes(state.analysis_plan, result)
    return {"analysis_result": result, "warnings": warnings}


# --- 5b. ML route: plan -> validate -> train --------------------------------------------

ML_UNAVAILABLE_MESSAGE = "The ML workflow is not configured on this server."


@_node("ml_planner")
def ml_planner(state: WorkflowState, context: WorkflowContext) -> Update:
    """Request + context -> MLPlan (LLM call); same bounded repair as the analysis planner."""
    assert state.dataset_context is not None  # noqa: S101 - guaranteed by routing
    planner = context.ml_planner
    if planner is None:
        return _fail("ml_planner", "request", "ML_UNAVAILABLE", ML_UNAVAILABLE_MESSAGE, 503)
    attempt = state.planning_attempts + 1
    rejected = state.validation_result is not None and not state.validation_result.valid
    request = MLPlanningRequest(
        question=state.user_question,
        context=state.dataset_context,
        attempt=attempt,
        feedback=tuple(state.validation_result.issues) if state.validation_result else (),
        previous_plan=state.ml_plan if rejected else None,
    )
    return _plan(
        "ml_planner",
        context,
        attempt,
        {"planning_attempts": attempt, "planner_name": planner.name},
        lambda: planner.create_plan(request),
        MLPlan,
        "ml_plan",
        "INVALID_ML_PLAN",
    )


def ml_columns_from_context(context: DatasetContext) -> list[MLColumn]:
    return [
        MLColumn(
            name=c.name,
            dtype=c.dtype,
            unique_count=c.unique_count,
            missing_pct=c.missing_pct,
            is_likely_id=c.is_likely_id,
        )
        for c in context.columns
    ]


@_node("ml_validator")
def ml_validator(state: WorkflowState, context: WorkflowContext) -> Update:
    """Re-validate structure, then the ML engine's schema/profile rules (no data read)."""
    assert state.ml_plan is not None  # noqa: S101 - guaranteed by routing
    assert state.dataset_context is not None  # noqa: S101
    try:
        plan = MLPlan.model_validate(state.ml_plan.model_dump(mode="json"))
        issues = [
            PlanIssueModel(path=i.path, code=i.code, message=i.message)
            for i in validate_ml_plan(
                plan, ml_columns_from_context(state.dataset_context), context.ml_limits
            )
        ]
    except ValidationError as exc:
        plan, issues = state.ml_plan, _pydantic_issues(exc)
    if not issues:
        result = ValidationResult(valid=True, attempt=state.planning_attempts)
        return {"validation_result": result, "ml_plan": plan}
    return _rejected_attempt(
        "ml_validator",
        context,
        state.planning_attempts,
        "INVALID_ML_PLAN",
        "The ML plan is not valid for this dataset.",
        issues,
    )


@_node("ml_trainer")
def ml_trainer(state: WorkflowState, context: WorkflowContext) -> Update:
    """Train/evaluate/track through the owner-bound ML tool (the only ML execution)."""
    validation = state.validation_result
    if (
        validation is None
        or not validation.valid
        or state.ml_plan is None
        or state.dataset_context is None
    ):
        # Defence in depth: routing must never get here without a validated plan.
        raise RuntimeError("ml_trainer reached without a validated ML plan")
    tool = context.ml_training_tool
    if tool is None:
        return _fail("ml_trainer", "request", "ML_UNAVAILABLE", ML_UNAVAILABLE_MESSAGE, 503)
    try:
        result = tool(
            MLTrainingInput(
                dataset_id=state.dataset_context.dataset_id,
                version_id=state.dataset_context.version_id,  # pinned: what was validated
                plan=state.ml_plan,
                workflow_id=state.workflow_id,
            )
        )
    except InvalidMLPlanError as exc:  # the engine's own, independent validation
        return _fail("ml_trainer", "validation", exc.code, exc.message, 422, exc.issues)
    except MLDataError as exc:  # the data cannot support the plan (documented hard rules)
        return _from_app_error("ml_trainer", "validation", exc)
    except NotFoundError as exc:
        return _from_app_error("ml_trainer", "not_found", exc)
    except AppError as exc:  # limits, timeout, tracking unavailable, training failure
        return _from_app_error("ml_trainer", "execution", exc)
    return {"ml_result": result}


# --- 6. visualization planner -----------------------------------------------------------------


@_node("visualization_planner")
def visualization_planner(state: WorkflowState, context: WorkflowContext) -> Update:
    """Pick validated chart specs. Non-fatal: the computed answer stands without a chart."""
    try:
        if state.route == "ml":
            assert state.ml_result is not None  # noqa: S101 - guaranteed by routing
            charts = plan_ml_visualizations(state.ml_result)
            return {
                "ml_visualizations": charts,
                "visualization_spec": charts[0].spec if charts else None,
            }
        assert state.analysis_plan is not None  # noqa: S101 - guaranteed by routing
        assert state.analysis_result is not None  # noqa: S101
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
    if state.route == "ml":
        assert state.ml_result is not None  # noqa: S101
        return {
            "report_data": build_ml_report_data(
                question=state.user_question,
                context=state.dataset_context,
                result=state.ml_result,
                visualization=state.visualization_spec,
                warnings=state.warnings,
                workflow_id=state.workflow_id,
                request_id=state.request_id,
                planner=state.planner_name or "unknown",
                steps=state.steps,
                generated_at=context.clock(),
            )
        }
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

# Why the fact-only summary is shown, by error code: the warning states the real cause.
_FALLBACK_CAUSES = {
    "REPORT_GROUNDING_FAILED": (
        "The generated summary contained statements that could not be verified against the results"
    ),
    "LLM_SCHEMA_MISMATCH": "The language model's summary did not have the required structure",
    "LLM_MALFORMED_OUTPUT": "The language model's summary was not valid JSON",
    "LLM_OUTPUT_TOO_LONG": "The language model's summary exceeded the allowed length",
    "LLM_REFUSED": "The language model declined to write the summary",
    "LLM_TIMEOUT": "The language model did not respond in time for the summary",
    "LLM_RATE_LIMITED": "The language model provider's rate limit was reached",
    "LLM_USAGE_LIMIT_EXCEEDED": "This account's daily limit of language model requests was reached",
    "LLM_USAGE_UNAVAILABLE": "The language model usage limit could not be checked",
}
_FALLBACK_DEFAULT_CAUSE = "The language model could not write the summary"


def narrative_fallback_warning(code: str) -> str:
    cause = _FALLBACK_CAUSES.get(code, _FALLBACK_DEFAULT_CAUSE)
    return f"{cause}; a fact-only summary is shown instead."


@_node("report_narrative")
def report_narrative(state: WorkflowState, context: WorkflowContext) -> Update:
    """Grounded narrative from the report facts. Non-fatal: falls back to fact-only text."""
    assert state.report_data is not None  # noqa: S101 - guaranteed by routing
    report = state.report_data
    try:
        narrative = context.report_writer.write(report)
    except NarrativeRejectedError as exc:  # every attempt rejected (grounding or structure)
        return _narrative_fallback(
            report, exc.code, exc.grounding_issues, exc.output_issues, exc.attempts
        )
    except LLMError as exc:  # provider failure or refusal: not repairable by re-asking
        return _narrative_fallback(report, exc.code, [], [], 0)
    return {"report_data": report.model_copy(update={"narrative": narrative})}


def _narrative_fallback(
    report: ReportData,
    code: str,
    issues: list[GroundingIssue],
    output_issues: list[OutputIssue],
    attempts: int,
) -> Update:
    error = WorkflowError(
        kind="report",
        code=code,
        message=narrative_fallback_warning(code),
        node="report_narrative",
        fatal=False,
        http_status=200,
    )
    narrative = fact_only_narrative(
        report, rejected=issues, rejected_output=output_issues, llm_attempts=attempts
    )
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
    "interrupted": "failed",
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
