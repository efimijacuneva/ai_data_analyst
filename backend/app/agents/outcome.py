"""What a finished workflow publishes: the result, or the reason it did not produce one.

The job runner stores this document in object storage (never in the jobs table) and the
jobs API returns it. It holds the same fields the synchronous endpoint used to return:
plans, computed results, chart specs, the grounded report, step records and LLM call
metadata. Never the question, prompts or raw completions, never dataset rows beyond the
engine's bounded result.
"""

import uuid

from pydantic import BaseModel, ConfigDict

from app.agents.models import ErrorKind, PlanIssueModel, StepRecord, ValidationResult
from app.agents.report import ReportData
from app.agents.state import WorkflowState, WorkflowStatus
from app.agents.visualization import MLVisualization, VisualizationSpec
from app.llm.structured import LLMCallRecord
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLTrainingResult


class WorkflowResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: uuid.UUID
    status: WorkflowStatus
    intent: str | None
    route: str | None
    planner: str | None
    planning_attempts: int
    analysis_plan: AnalysisPlan | None
    validation: ValidationResult | None
    analysis_result: AnalysisResult | None
    ml_plan: MLPlan | None
    ml_result: MLTrainingResult | None
    ml_visualizations: list[MLVisualization]
    visualization_spec: VisualizationSpec | None
    report_data: ReportData | None
    warnings: list[str]
    steps: list[StepRecord]
    llm_calls: list[LLMCallRecord]


class WorkflowFailure(BaseModel):
    """Why a workflow stopped. Internal and not-found failures carry no details."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: uuid.UUID
    status: WorkflowStatus
    kind: ErrorKind | None
    code: str
    message: str
    node: str | None = None
    issues: list[PlanIssueModel] = []
    analysis_plan: AnalysisPlan | None = None
    ml_plan: MLPlan | None = None
    steps: list[StepRecord] = []
    llm_calls: list[LLMCallRecord] = []


class WorkflowOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: WorkflowResult | None = None
    failure: WorkflowFailure | None = None


INTERNAL_CODE = "UNEXPECTED_WORKFLOW_FAILURE"
INTERNAL_MESSAGE = "An unexpected error occurred in the analysis workflow."


def workflow_outcome(state: WorkflowState) -> WorkflowOutcome:
    if state.status == "succeeded":
        return WorkflowOutcome(result=workflow_result(state))
    return WorkflowOutcome(failure=workflow_failure(state))


def workflow_result(state: WorkflowState) -> WorkflowResult:
    return WorkflowResult(
        workflow_id=state.workflow_id,
        status=state.status,
        intent=state.intent,
        route=state.route,
        planner=state.planner_name,
        planning_attempts=state.planning_attempts,
        analysis_plan=state.analysis_plan,
        validation=state.validation_result,
        analysis_result=state.analysis_result,
        ml_plan=state.ml_plan,
        ml_result=state.ml_result,
        ml_visualizations=state.ml_visualizations,
        visualization_spec=state.visualization_spec,
        report_data=state.report_data,
        warnings=state.warnings,
        steps=state.steps,
        llm_calls=state.llm_calls,
    )


def workflow_failure(state: WorkflowState) -> WorkflowFailure:
    error = state.fatal_error
    if error is None or error.kind == "internal":
        # Internals stay in the logs; the client gets a stable code and the workflow id.
        return WorkflowFailure(
            workflow_id=state.workflow_id,
            status=state.status,
            kind="internal",
            code=error.code if error else INTERNAL_CODE,
            message=error.message if error else INTERNAL_MESSAGE,
        )
    if error.kind == "not_found":  # reveals nothing beyond "not found"
        return WorkflowFailure(
            workflow_id=state.workflow_id,
            status=state.status,
            kind=error.kind,
            code=error.code,
            message=error.message,
        )
    return WorkflowFailure(
        workflow_id=state.workflow_id,
        status=state.status,
        kind=error.kind,
        code=error.code,
        message=error.message,
        node=error.node,
        issues=list(error.details),
        analysis_plan=state.analysis_plan,
        ml_plan=state.ml_plan,
        steps=state.steps,
        llm_calls=state.llm_calls,
    )
