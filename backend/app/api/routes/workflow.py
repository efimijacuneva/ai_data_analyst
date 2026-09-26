"""Run the LangGraph workflow synchronously (Phase 5-7 test/demo endpoint).

Not the product API: the persistent, asynchronous ``/api/v1/analyses`` resource
arrives with the worker in Phase 9 and will run this same workflow. Routing, planning
and the narrative use the configured LLM provider (LLM_PROVIDER; the default "fake"
provider is an offline demo model that knows the registered example questions).
Predictive questions take the ML route (Phase 7): MLPlan -> validation -> MLService.
"""

import uuid
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.agents.models import StepRecord, ValidationResult
from app.agents.report import ReportData
from app.agents.state import MAX_QUESTION_LENGTH, WorkflowState, WorkflowStatus
from app.agents.visualization import MLVisualization, VisualizationSpec
from app.api.dependencies import AnalysisWorkflowDep, CurrentUser
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.llm.structured import LLMCallRecord
from app.schemas.errors import ErrorResponse
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLTrainingResult

router = APIRouter(prefix="/datasets", tags=["analysis workflow"])


class WorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)
    version_id: uuid.UUID | None = None


class WorkflowRunResponse(BaseModel):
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


class WorkflowFailedError(AppError):
    """Carries the failed workflow's own error code and HTTP status."""

    def __init__(self, state: WorkflowState) -> None:
        error = state.fatal_error
        if error is None or error.kind == "internal":
            super().__init__(details={"workflow_id": str(state.workflow_id)})
            self.status_code = 500
            return
        details: dict[str, Any] | None = None
        if error.kind != "not_found":  # a 404 reveals nothing beyond "not found"
            details = {
                "workflow_id": str(state.workflow_id),
                "status": state.status,
                "node": error.node,
                "issues": [issue.model_dump() for issue in error.details],
                "analysis_plan": (
                    state.analysis_plan.model_dump(mode="json") if state.analysis_plan else None
                ),
                "ml_plan": state.ml_plan.model_dump(mode="json") if state.ml_plan else None,
                "steps": [step.model_dump() for step in state.steps],
                "llm_calls": [call.model_dump() for call in state.llm_calls],
            }
        super().__init__(error.message, code=error.code, details=details)
        self.status_code = error.http_status


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


@router.post(
    "/{dataset_id}/workflow",
    summary="Run the LangGraph workflow (analysis or ML route, grounded report)",
    description=(
        "question -> intent routing -> dataset context -> analysis route: LLM planner "
        "(AnalysisPlan, never SQL) -> validator (bounded repair) -> AnalysisEngine; or ML "
        "route: LLM ML planner (MLPlan, never code) -> validator -> MLService (allowlisted "
        "models, MLflow) -> visualization specs -> report data -> grounded narrative. With the "
        "default offline provider (LLM_PROVIDER=fake) only registered example questions are "
        "understood (e.g. 'total revenue by category', 'predict churn')."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Dataset or version not found (or owned by another user)."),
        422: _error(
            "Unsupported question (UNSUPPORTED_REQUEST, INTENT_NOT_RECOGNIZED), no valid plan "
            "(INVALID_ANALYSIS_PLAN, PLANNING_ATTEMPTS_EXHAUSTED, LLM_MALFORMED_OUTPUT, "
            "LLM_REFUSED) or an engine limit (RESULT_TOO_LARGE, QUERY_TIMEOUT, ...). `details` "
            "holds the workflow id, failing node, issues, plan, executed steps and LLM calls."
        ),
        502: _error("The LLM provider rejected the request (LLM_REQUEST_FAILED)."),
        503: _error(
            "LLM provider unavailable, rate limited or misconfigured (LLM_UNAVAILABLE, "
            "LLM_RATE_LIMITED, LLM_AUTHENTICATION_FAILED, LLM_NOT_CONFIGURED)."
        ),
        504: _error("The LLM provider did not answer in time (LLM_TIMEOUT)."),
    },
)
def run_workflow(
    dataset_id: uuid.UUID, body: WorkflowRequest, user: CurrentUser, workflow: AnalysisWorkflowDep
) -> WorkflowRunResponse:
    state = workflow.run(
        owner_id=user.id,
        dataset_id=dataset_id,
        question=body.question,
        version_id=body.version_id,
        request_id=request_id_var.get(),
    )
    if state.status != "succeeded":
        raise WorkflowFailedError(state)
    return WorkflowRunResponse(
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
