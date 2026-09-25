"""AnalysisWorkflow: runs the graph for one authenticated request.

Wiring (who gets which dependency) lives here, not in the nodes:

    AnalysisWorkflow.run
      -> WorkflowState (validated before the graph sees it)
      -> LangGraph (nodes use owner-bound tools from WorkflowContext)
      -> final WorkflowState (status, plan, result, visualization, report, errors)
"""

import logging
import time
import uuid

from sqlalchemy.orm import Session

from app.agents.graph import RECURSION_LIMIT, CompiledWorkflow, default_graph
from app.agents.nodes import WorkflowContext
from app.agents.planner import Planner, demo_planner
from app.agents.state import WorkflowState
from app.agents.tools import EngineAnalysisExecutionTool, ServiceDatasetContextTool
from app.core.config import Settings
from app.core.logging import bind_context
from app.services.analysis.errors import PlanIssue
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.service import AnalysisEngine, validate_plan
from app.services.datasets import DatasetService
from app.services.storage.base import ObjectStorage

logger = logging.getLogger(__name__)


def build_planner(settings: Settings) -> Planner:
    """The Phase 6 swap point: select an LLM-backed planner from settings here."""
    if settings.agent_planner == "deterministic":
        return demo_planner()
    raise ValueError(f"Unknown planner {settings.agent_planner!r}")  # pragma: no cover


def create_workflow_context(
    *,
    session: Session,
    storage: ObjectStorage,
    settings: Settings,
    owner_id: uuid.UUID,
    planner: Planner | None = None,
) -> WorkflowContext:
    def schema_validator(
        plan: AnalysisPlan, column_schema: list[dict[str, str]]
    ) -> list[PlanIssue]:
        return validate_plan(plan, column_schema, settings)

    return WorkflowContext(
        dataset_context_tool=ServiceDatasetContextTool(
            DatasetService(session, storage, settings), owner_id
        ),
        execution_tool=EngineAnalysisExecutionTool(
            AnalysisEngine(session, storage, settings), owner_id
        ),
        planner=planner or build_planner(settings),
        validate_plan=schema_validator,
        max_planning_attempts=settings.agent_max_planning_attempts,
    )


class AnalysisWorkflow:
    def __init__(self, context: WorkflowContext, graph: CompiledWorkflow | None = None) -> None:
        self._context = context
        self._graph = graph or default_graph()

    def run(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        question: str,
        version_id: uuid.UUID | None = None,
        request_id: str | None = None,
    ) -> WorkflowState:
        # Built and validated here: the graph never receives an unvalidated dict.
        initial = WorkflowState(
            workflow_id=uuid.uuid4(),
            request_id=request_id,
            user_id=owner_id,
            dataset_id=dataset_id,
            dataset_version_id=version_id,
            user_question=question,
        )
        started = time.perf_counter()
        with bind_context(user_id=str(owner_id), dataset_id=str(dataset_id)):
            output = self._graph.invoke(
                initial, context=self._context, config={"recursion_limit": RECURSION_LIMIT}
            )
        final = WorkflowState.model_validate(output)
        logger.info(
            "workflow_completed",
            extra={
                # Never the question text: it may contain sensitive information.
                "workflow_id": str(final.workflow_id),
                "dataset_id": str(dataset_id),
                "status": final.status,
                "planner": final.planner_name,
                "planning_attempts": final.planning_attempts,
                "nodes": len(final.steps),
                "error_code": final.fatal_error.code if final.fatal_error else None,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
        return final
