"""Typed workflow state shared by every node of the analysis graph.

The state holds identifiers, bounded metadata and structured results, never raw
datasets, credentials or tokens. Nodes return partial updates; list fields with an
``operator.add`` reducer accumulate across nodes (errors, warnings, step records).
"""

import operator
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.models import (
    DatasetContext,
    StepRecord,
    ValidationResult,
    WorkflowError,
)
from app.agents.report import ReportData
from app.agents.visualization import MLVisualization, VisualizationSpec
from app.llm.structured import LLMCallRecord
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLTrainingResult

MAX_QUESTION_LENGTH = 2000

Route = Literal["analysis", "ml"]
Intent = Literal["analysis", "ml", "unsupported"]
WorkflowStatus = Literal[
    "running", "succeeded", "planning_failed", "validation_failed", "execution_failed", "failed"
]


# --- the state ---------------------------------------------------------------------------


class WorkflowState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # identity (references only; the authenticated user object never enters the state)
    workflow_id: uuid.UUID
    request_id: str | None = None
    user_id: uuid.UUID
    dataset_id: uuid.UUID
    dataset_version_id: uuid.UUID | None = None  # requested; the resolved one is in context
    user_question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)

    # produced by the nodes, in order
    intent: Intent | None = None  # the router's validated classification
    route: Route | None = None  # the graph's decision (nodes.ROUTES)
    dataset_context: DatasetContext | None = None
    planner_name: str | None = None
    planning_attempts: int = 0
    analysis_plan: AnalysisPlan | None = None
    validation_result: ValidationResult | None = None
    analysis_result: AnalysisResult | None = None
    # ML route (Phase 7): validated plan, training/evaluation result, chart specs + data
    ml_plan: MLPlan | None = None
    ml_result: MLTrainingResult | None = None
    ml_visualizations: list[MLVisualization] = Field(default_factory=list)
    visualization_spec: VisualizationSpec | None = None
    report_data: ReportData | None = None

    # control
    current_step: str = "start"
    status: WorkflowStatus = "running"
    fatal_error: WorkflowError | None = None
    errors: Annotated[list[WorkflowError], operator.add] = Field(default_factory=list)
    warnings: Annotated[list[str], operator.add] = Field(default_factory=list)
    steps: Annotated[list[StepRecord], operator.add] = Field(default_factory=list)
    # Usage metadata of every LLM call (never prompt or completion text); the same records
    # become Langfuse generations through the recorder's listener (Phase 8).
    llm_calls: Annotated[list[LLMCallRecord], operator.add] = Field(default_factory=list)

    @property
    def visited_nodes(self) -> list[str]:
        return [step.node for step in self.steps]
