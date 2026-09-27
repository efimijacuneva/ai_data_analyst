"""Analysis workflow topology (LangGraph).

    START -> orchestrator -> dataset_context
          dataset_context --route analysis--> analysis_planner -> analysis_validator
                          --route ml-------> ml_planner -> ml_validator
          *_planner --unusable answer, attempts left--> *_planner             (bounded)
          analysis_validator --valid--> analysis_executor -> visualization_planner
          ml_validator       --valid--> ml_trainer        -> visualization_planner
          *_validator --invalid, attempts left--> *_planner                    (bounded)
                      --invalid, no attempts--> handle_failure
          visualization_planner -> report_preparation -> report_narrative -> complete -> END
    Any node that sets ``fatal_error`` routes to handle_failure -> END.

The orchestrator only yields a route from ``nodes.ROUTES``; no model output names a
node.

All routing is in the pure functions below (state -> next node), so it can be
unit-tested without running the graph.
"""

from enum import Enum
from functools import lru_cache
from typing import Any, Literal, get_args

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel

from app.agents import nodes
from app.agents.nodes import WorkflowContext
from app.agents.state import WorkflowState

FAILURE: Literal["handle_failure"] = "handle_failure"
# Hard stop independent of routing: 10 nodes on the happy path + at most 2 extra
# plan/validate rounds (AGENT_MAX_PLANNING_ATTEMPTS <= 3) = 14 steps.
RECURSION_LIMIT = 20

CompiledWorkflow = CompiledStateGraph[WorkflowState, WorkflowContext, WorkflowState, WorkflowState]


def after_orchestrator(state: WorkflowState) -> Literal["dataset_context", "handle_failure"]:
    # Every route (analysis, ml) starts by loading the dataset context.
    return FAILURE if state.fatal_error or state.route is None else "dataset_context"


def after_dataset_context(
    state: WorkflowState,
) -> Literal["analysis_planner", "ml_planner", "handle_failure"]:
    if state.fatal_error:
        return FAILURE
    return "ml_planner" if state.route == "ml" else "analysis_planner"


def after_planner(
    state: WorkflowState,
) -> Literal["analysis_validator", "analysis_planner", "handle_failure"]:
    if state.fatal_error:
        return FAILURE
    # No plan without a fatal error: the planner granted a repair attempt.
    return "analysis_planner" if state.analysis_plan is None else "analysis_validator"


def after_validator(
    state: WorkflowState,
) -> Literal["analysis_executor", "analysis_planner", "handle_failure"]:
    if state.fatal_error:
        return FAILURE
    if state.validation_result is not None and state.validation_result.valid:
        return "analysis_executor"
    # Invalid without a fatal error means the validator granted another attempt.
    return "analysis_planner"


def after_ml_planner(
    state: WorkflowState,
) -> Literal["ml_validator", "ml_planner", "handle_failure"]:
    if state.fatal_error:
        return FAILURE
    return "ml_planner" if state.ml_plan is None else "ml_validator"


def after_ml_validator(
    state: WorkflowState,
) -> Literal["ml_trainer", "ml_planner", "handle_failure"]:
    if state.fatal_error:
        return FAILURE
    if state.validation_result is not None and state.validation_result.valid:
        return "ml_trainer"
    return "ml_planner"


def after_ml_trainer(state: WorkflowState) -> Literal["visualization_planner", "handle_failure"]:
    return FAILURE if state.fatal_error or state.ml_result is None else "visualization_planner"


def after_executor(state: WorkflowState) -> Literal["visualization_planner", "handle_failure"]:
    return (
        FAILURE if state.fatal_error or state.analysis_result is None else "visualization_planner"
    )


def after_report(state: WorkflowState) -> Literal["report_narrative", "handle_failure"]:
    return FAILURE if state.fatal_error or state.report_data is None else "report_narrative"


def after_narrative(state: WorkflowState) -> Literal["complete", "handle_failure"]:
    return FAILURE if state.fatal_error or state.report_data is None else "complete"


def build_analysis_graph(checkpointer: BaseCheckpointSaver[str] | None = None) -> CompiledWorkflow:
    builder = StateGraph(WorkflowState, context_schema=WorkflowContext)
    for node in (
        nodes.orchestrator,
        nodes.dataset_context,
        nodes.analysis_planner,
        nodes.analysis_validator,
        nodes.analysis_executor,
        nodes.ml_planner,
        nodes.ml_validator,
        nodes.ml_trainer,
        nodes.visualization_planner,
        nodes.report_preparation,
        nodes.report_narrative,
        nodes.complete,
        nodes.handle_failure,
    ):
        builder.add_node(node.__name__, node)

    builder.add_edge(START, "orchestrator")
    builder.add_conditional_edges("orchestrator", after_orchestrator)
    builder.add_conditional_edges("dataset_context", after_dataset_context)
    builder.add_conditional_edges("analysis_planner", after_planner)
    builder.add_conditional_edges("analysis_validator", after_validator)
    builder.add_conditional_edges("analysis_executor", after_executor)
    builder.add_conditional_edges("ml_planner", after_ml_planner)
    builder.add_conditional_edges("ml_validator", after_ml_validator)
    builder.add_conditional_edges("ml_trainer", after_ml_trainer)
    builder.add_edge("visualization_planner", "report_preparation")
    builder.add_conditional_edges("report_preparation", after_report)
    builder.add_conditional_edges("report_narrative", after_narrative)
    builder.add_edge("complete", END)
    builder.add_edge(FAILURE, END)
    return builder.compile(checkpointer=checkpointer)


@lru_cache(maxsize=1)
def default_graph() -> CompiledWorkflow:
    """Compiled once per process. No checkpointer: state lives only for one invocation.
    Durability is at the job level (app/workers): a job is retried as a whole, with the
    same workflow id, never resumed mid-graph."""
    return build_analysis_graph()


def state_types(root: type[BaseModel] = WorkflowState) -> set[type]:
    """Every model/enum class reachable from the state schema."""
    found: set[type] = set()
    pending: list[Any] = [root]
    while pending:
        item = pending.pop()
        if isinstance(item, type) and issubclass(item, BaseModel | Enum):
            if item in found:
                continue
            found.add(item)
            if issubclass(item, BaseModel):
                pending.extend(field.annotation for field in item.model_fields.values())
        else:
            pending.extend(get_args(item))
    return found


def checkpoint_serializer() -> JsonPlusSerializer:
    """Serializer for a checkpointer that may only revive our own state types.

    Checkpoints are deserialized, so an explicit allowlist is required: anything else
    in a (tampered) checkpoint is refused. Ready for a persistent saver; the workflow
    currently runs without a checkpointer.
    """
    allowed = sorted((t.__module__, t.__qualname__) for t in state_types())
    return JsonPlusSerializer(allowed_msgpack_modules=allowed)
