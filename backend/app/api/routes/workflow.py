"""Phase 5: run the LangGraph analysis workflow synchronously (test/demo endpoint).

Not the product API: the persistent, asynchronous ``/api/v1/analyses`` resource
arrives with the worker in Phase 9 and will run this same workflow. Until Phase 6 the
planner is deterministic and only understands registered example questions.
"""

import uuid
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.agents.models import StepRecord, ValidationResult
from app.agents.report import ReportData
from app.agents.state import MAX_QUESTION_LENGTH, WorkflowState, WorkflowStatus
from app.agents.visualization import VisualizationSpec
from app.api.dependencies import AnalysisWorkflowDep, CurrentUser
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.schemas.errors import ErrorResponse
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult

router = APIRouter(prefix="/datasets", tags=["analysis workflow"])


class WorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)
    version_id: uuid.UUID | None = None


class WorkflowRunResponse(BaseModel):
    workflow_id: uuid.UUID
    status: WorkflowStatus
    planner: str | None
    planning_attempts: int
    analysis_plan: AnalysisPlan | None
    validation: ValidationResult | None
    analysis_result: AnalysisResult | None
    visualization_spec: VisualizationSpec | None
    report_data: ReportData | None
    warnings: list[str]
    steps: list[StepRecord]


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
                "steps": [step.model_dump() for step in state.steps],
            }
        super().__init__(error.message, code=error.code, details=details)
        self.status_code = error.http_status


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


@router.post(
    "/{dataset_id}/workflow",
    summary="Run the LangGraph analysis workflow (Phase 5, deterministic planner)",
    description=(
        "question -> orchestrator -> dataset context -> planner -> validator -> "
        "AnalysisEngine -> visualization spec -> report data. Until Phase 6 only registered "
        "example questions are understood (e.g. 'total revenue by category')."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Dataset or version not found (or owned by another user)."),
        422: _error(
            "Unsupported question (UNSUPPORTED_REQUEST), invalid plan (INVALID_ANALYSIS_PLAN) "
            "or an engine limit (RESULT_TOO_LARGE, QUERY_TIMEOUT, ...). `details` holds the "
            "workflow id, failing node, issues, plan and executed steps."
        ),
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
        planner=state.planner_name,
        planning_attempts=state.planning_attempts,
        analysis_plan=state.analysis_plan,
        validation=state.validation_result,
        analysis_result=state.analysis_result,
        visualization_spec=state.visualization_spec,
        report_data=state.report_data,
        warnings=state.warnings,
        steps=state.steps,
    )
