"""AnalysisWorkflow: runs the graph for one owner-bound request (in production, one
background job executed by the worker; see app/workers/runner.py).

Wiring (who gets which dependency) lives here, not in the nodes:

    AnalysisWorkflow.run
      -> WorkflowState (validated before the graph sees it)
      -> LangGraph (nodes use owner-bound tools from WorkflowContext)
      -> final WorkflowState (status, plan, result, visualization, report, errors)
"""

import dataclasses
import logging
import time
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.agents.demo import demo_responder
from app.agents.graph import RECURSION_LIMIT, CompiledWorkflow, default_graph
from app.agents.ml_planner import LLMMLPlanner, MLPlanner
from app.agents.narrative import FactOnlyReportWriter, LLMReportWriter, ReportWriter
from app.agents.nodes import ALL_ROUTES, StopCheck, WorkflowContext, _never_stop
from app.agents.observation import fail_trace, finish_trace, start_trace
from app.agents.planner import LLMPlanner, Planner, demo_planner
from app.agents.routing import IntentRouter, LLMIntentRouter, StaticIntentRouter
from app.agents.state import Route, WorkflowState
from app.agents.tools import (
    EngineAnalysisExecutionTool,
    ServiceDatasetContextTool,
    ServiceMLTrainingTool,
)
from app.core.config import Settings
from app.core.logging import bind_context
from app.llm.base import LLMProvider
from app.llm.factory import build_llm_provider
from app.llm.structured import LLMCallRecorder
from app.observability.base import NOOP_TRACER, Tracer, WorkflowTraceStart
from app.services.analysis.errors import PlanIssue
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.service import AnalysisEngine, validate_plan
from app.services.datasets import DatasetService
from app.services.ml.service import MLService
from app.services.ml.tracking import ExperimentTracker
from app.services.ml.validation import MLLimits
from app.services.storage.base import ObjectStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentComponents:
    planner: Planner
    router: IntentRouter
    report_writer: ReportWriter
    llm_calls: LLMCallRecorder
    ml_planner: MLPlanner | None = None  # None: no LLM, so no ML route


def build_agent_components(
    settings: Settings, *, provider: LLMProvider | None = None
) -> AgentComponents:
    """Select planner/router/report writer from settings (the only place that does).

    ``AGENT_PLANNER=deterministic`` uses no model at all (and so has no ML route). Otherwise
    one provider (built by app.llm.factory from LLM_PROVIDER; the offline demo responder
    backs the fake provider) serves routing, analysis and ML planning and, if enabled,
    the narrative.
    """
    recorder = LLMCallRecorder()
    if settings.agent_planner == "deterministic":
        return AgentComponents(
            planner=demo_planner(),
            router=StaticIntentRouter(),
            report_writer=FactOnlyReportWriter(),
            llm_calls=recorder,
        )
    llm = provider or build_llm_provider(settings, fake_responder=demo_responder)
    tokens = settings.llm_max_output_tokens
    return AgentComponents(
        planner=LLMPlanner(llm, max_output_tokens=tokens, recorder=recorder),
        router=LLMIntentRouter(llm, max_output_tokens=tokens, recorder=recorder),
        report_writer=(
            LLMReportWriter(llm, max_output_tokens=tokens, recorder=recorder)
            if settings.agent_report_narrative
            else FactOnlyReportWriter()
        ),
        llm_calls=recorder,
        ml_planner=LLMMLPlanner(
            llm,
            limits=MLLimits.from_settings(settings),
            max_output_tokens=tokens,
            recorder=recorder,
        ),
    )


def create_workflow_context(
    *,
    session: Session,
    storage: ObjectStorage,
    settings: Settings,
    owner_id: uuid.UUID,
    provider: LLMProvider | None = None,
    ml_tracker: ExperimentTracker | None = None,
    tracer: Tracer = NOOP_TRACER,
    allowed_routes: frozenset[Route] = ALL_ROUTES,
    stop_check: StopCheck = _never_stop,
) -> WorkflowContext:
    def schema_validator(
        plan: AnalysisPlan, column_schema: list[dict[str, str]]
    ) -> list[PlanIssue]:
        return validate_plan(plan, column_schema, settings)

    components = build_agent_components(settings, provider=provider)
    return WorkflowContext(
        dataset_context_tool=ServiceDatasetContextTool(
            DatasetService(session, storage, settings), owner_id
        ),
        execution_tool=EngineAnalysisExecutionTool(
            AnalysisEngine(session, storage, settings), owner_id
        ),
        planner=components.planner,
        validate_plan=schema_validator,
        max_planning_attempts=settings.agent_max_planning_attempts,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        ml_planner=components.ml_planner,
        ml_training_tool=ServiceMLTrainingTool(
            MLService(session, storage, settings, tracker=ml_tracker), owner_id
        ),
        ml_limits=MLLimits.from_settings(settings),
        tracer=tracer,
        allowed_routes=allowed_routes,
        stop_check=stop_check,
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
        workflow_id: uuid.UUID | None = None,
        job_id: uuid.UUID | None = None,
    ) -> WorkflowState:
        """``workflow_id``: a background job passes its own, so every attempt of one job is
        the same logical workflow (one Langfuse trace id, one MLflow ``ada.workflow_id``)."""
        # Built and validated here: the graph never receives an unvalidated dict.
        initial = WorkflowState(
            workflow_id=workflow_id or uuid.uuid4(),
            request_id=request_id,
            user_id=owner_id,
            dataset_id=dataset_id,
            dataset_version_id=version_id,
            user_question=question,
        )
        started = time.perf_counter()
        # One trace per run (no-op unless Langfuse is enabled). It only observes: every
        # call into it is guarded, and it never sees the question or any data.
        trace = start_trace(
            self._context.tracer,
            WorkflowTraceStart(
                workflow_id=initial.workflow_id,
                user_id=owner_id,
                dataset_id=dataset_id,
                requested_version_id=version_id,
                request_id=request_id,
                job_id=job_id,
            ),
        )
        context = dataclasses.replace(self._context, trace=trace)
        context.llm_calls.listener = trace
        try:
            with bind_context(user_id=str(owner_id), dataset_id=str(dataset_id)):
                output = self._graph.invoke(
                    initial, context=context, config={"recursion_limit": RECURSION_LIMIT}
                )
        except BaseException:
            fail_trace(trace)
            raise
        finally:
            context.llm_calls.listener = None
        final = WorkflowState.model_validate(output)
        finish_trace(trace, final, round((time.perf_counter() - started) * 1000, 2))
        logger.info(
            "workflow_completed",
            extra={
                # Never the question text: it may contain sensitive information.
                "workflow_id": str(final.workflow_id),
                "dataset_id": str(dataset_id),
                "status": final.status,
                "planner": final.planner_name,
                "planning_attempts": final.planning_attempts,
                "intent": final.intent,
                "route": final.route,
                "llm_calls": len(final.llm_calls),
                "llm_usage_total": sum(c.usage.total or 0 for c in final.llm_calls),
                "nodes": len(final.steps),
                "error_code": final.fatal_error.code if final.fatal_error else None,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
        return final
