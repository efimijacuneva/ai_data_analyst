"""What the workflow tells its trace: safe metadata extracted from state and updates.

This is the agent layer's only contact with observability, through the provider-neutral
``WorkflowTrace`` protocol. It reports identifiers, codes, counts and timings that the
graph already computed; it never passes the question, prompts, completions, plan
values, dataset rows or predictions. Every public helper swallows its own failures: a
bug here can cost a trace, never a workflow.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any

from app.agents.models import WorkflowError
from app.agents.report import ReportData
from app.agents.state import WorkflowState
from app.observability.base import NOOP_TRACE, Metadata, Tracer, WorkflowTrace, WorkflowTraceStart

logger = logging.getLogger(__name__)

PLANNERS = {"analysis_planner", "ml_planner"}
VALIDATORS = {"analysis_validator", "ml_validator"}
MAX_CODES = 10


def _guard(operation: str, call: Callable[[], None]) -> None:
    try:
        call()
    except Exception as exc:  # observability must never fail the workflow
        logger.warning(
            "observability_error", extra={"operation": operation, "error_type": type(exc).__name__}
        )


# --- workflow ---------------------------------------------------------------------------------


def start_trace(tracer: Tracer, start: WorkflowTraceStart) -> WorkflowTrace:
    try:
        return tracer.start_workflow(start)
    except Exception as exc:
        logger.warning(
            "observability_error",
            extra={"operation": "start_trace", "error_type": type(exc).__name__},
        )
        return NOOP_TRACE


def finish_trace(trace: WorkflowTrace, state: WorkflowState, duration_ms: float) -> None:
    _guard(
        "finish_trace",
        lambda: trace.finish(
            status=state.status,
            error_code=state.fatal_error.code if state.fatal_error else None,
            metadata=workflow_summary(state, duration_ms),
        ),
    )


def fail_trace(trace: WorkflowTrace) -> None:
    """The graph itself raised (should never happen): close the trace as failed."""
    _guard(
        "fail_trace",
        lambda: trace.finish(
            status="failed", error_code="UNEXPECTED_WORKFLOW_FAILURE", metadata={}
        ),
    )


def workflow_summary(state: WorkflowState, duration_ms: float) -> dict[str, Any]:
    error: WorkflowError | None = state.fatal_error
    summary: dict[str, Any] = {
        "route": state.route,
        "intent": state.intent,
        "planner": state.planner_name,
        "planning_attempts": state.planning_attempts,
        "node_count": len(state.steps),
        "warning_count": len(state.warnings),
        "llm_call_count": len(state.llm_calls),
        "llm_tokens_total": sum(c.usage.total or 0 for c in state.llm_calls),
        "failed_node": error.node if error else None,
        "duration_ms": duration_ms,
    }
    if state.dataset_context is not None:
        summary["dataset_version_id"] = str(state.dataset_context.version_id)
    if state.ml_result is not None:  # the MLflow <-> Langfuse link
        summary["model_id"] = str(state.ml_result.model_id)
        summary["mlflow_run_id"] = state.ml_result.tracking.run_id
        summary["mlflow_experiment_id"] = state.ml_result.tracking.experiment_id
    if state.report_data is not None:
        summary.update(_narrative(state.report_data))
    return summary


# --- nodes -----------------------------------------------------------------------------------


def observe_node_start(trace: WorkflowTrace, name: str, state: WorkflowState) -> None:
    _guard("node_start", lambda: trace.start_node(name, node_start_metadata(name, state)))


def observe_node_end(
    trace: WorkflowTrace, name: str, update: Mapping[str, Any], status: str
) -> None:
    def report() -> None:
        for event_name, metadata in node_events(name, update):
            trace.event(event_name, metadata)
        error = update.get("fatal_error")
        trace.end_node(
            name,
            status="error" if status == "error" else "ok",
            error_code=error.code if isinstance(error, WorkflowError) else None,
            metadata=node_end_metadata(name, update),
        )

    _guard("node_end", report)


def node_start_metadata(name: str, state: WorkflowState) -> dict[str, Any]:
    if name in PLANNERS:
        attempt = state.planning_attempts + 1
        return {"attempt": attempt, "retry_kind": "initial" if attempt == 1 else "planner_repair"}
    if name in VALIDATORS:
        return {"attempt": state.planning_attempts}
    return {}


def node_end_metadata(name: str, update: Mapping[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    errors = [e for e in update.get("errors", []) if isinstance(e, WorkflowError) and not e.fatal]
    if errors:
        metadata["error_code"] = errors[0].code  # non-fatal (e.g. visualization) problems
    if name == "orchestrator":
        metadata.update(intent=update.get("intent"), route=update.get("route"))
    elif name == "dataset_context" and (ctx := update.get("dataset_context")) is not None:
        metadata.update(
            dataset_version_id=str(ctx.version_id),
            version_number=ctx.version_number,
            row_count=ctx.row_count,
            column_count=ctx.column_count,
            profile_available=ctx.profile_available,
        )
    elif name in PLANNERS:
        plan_key = "analysis_plan" if name == "analysis_planner" else "ml_plan"
        attempt = update.get("planning_attempts")
        if update.get("fatal_error") is not None:
            outcome = "failed"
        elif update.get(plan_key) is not None:
            outcome = "plan"
        else:
            outcome = "repair_requested"
        metadata.update(attempt=attempt, outcome=outcome, planner=update.get("planner_name"))
    elif name in VALIDATORS and (result := update.get("validation_result")) is not None:
        metadata.update(
            attempt=result.attempt,
            valid=result.valid,
            issue_count=len(result.issues),
            issue_codes=",".join(sorted({i.code for i in result.issues})[:MAX_CODES]) or None,
        )
    elif name == "analysis_executor" and (result := update.get("analysis_result")) is not None:
        metadata.update(
            row_count=result.row_count, truncated=result.truncated, mode=result.execution.mode
        )
    elif name == "ml_trainer" and (result := update.get("ml_result")) is not None:
        evaluation = result.evaluation
        metadata.update(
            model_id=str(result.model_id),
            mlflow_run_id=result.tracking.run_id,
            mlflow_experiment_id=result.tracking.experiment_id,
            task_type=evaluation.task_type,
            selected_family=evaluation.selected_family,
            candidate_count=len(evaluation.candidates),
            rows_used=evaluation.rows_used,
            warning_count=len(evaluation.warnings),
        )
    elif name == "visualization_planner":
        spec = update.get("visualization_spec")
        metadata.update(
            chart_type=spec.chart_type if spec is not None else None,
            chart_count=len(update.get("ml_visualizations", [])) or (1 if spec else 0),
        )
    elif name == "report_preparation" and (report := update.get("report_data")) is not None:
        metadata.update(report_kind=report.kind, key_metric_count=len(report.key_metrics))
    elif name == "report_narrative" and (report := update.get("report_data")) is not None:
        metadata.update(_narrative(report))
    return metadata


def node_events(name: str, update: Mapping[str, Any]) -> list[tuple[str, Metadata]]:
    """Grounding is observed as its own event inside the narrative node."""
    report = update.get("report_data")
    if name != "report_narrative" or not isinstance(report, ReportData):
        return []
    return [("grounding", _narrative(report))]


def _narrative(report: ReportData) -> dict[str, Any]:
    narrative = report.narrative
    if narrative is None:
        return {}
    rejected = narrative.rejected_issues
    if narrative.grounding == "passed":
        grounding = "passed"
    elif rejected or narrative.llm_attempts:
        grounding = "fallback"  # LLM text rejected (or failed): fact-only text was used
    else:
        grounding = "not_applicable"
    return {
        "narrative_source": narrative.source,
        "grounding": grounding,
        "llm_attempts": narrative.llm_attempts,
        "rejected_issue_count": len(rejected),
        "rejected_issue_kinds": ",".join(sorted({i.kind for i in rejected})) or None,
    }
