"""Test doubles for the agent layer: fake tools and scripted planners.

They implement the same protocols as the real tools, so graph tests exercise the real
nodes, routing and validation with controllable inputs and failures.
"""

import datetime as dt
import uuid
from typing import Any

from app.agents.models import ColumnContext, DatasetContext
from app.agents.nodes import WorkflowContext
from app.agents.planner import PlanningRequest
from app.agents.state import WorkflowState
from app.agents.tools import AnalysisExecutionInput, DatasetContextInput
from app.agents.workflow import AnalysisWorkflow, build_agent_components
from app.llm.base import LLMProvider
from app.services.analysis.errors import PlanIssue
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import (
    AnalysisResult,
    ExecutionInfo,
    QueryInfo,
    ResultColumn,
)
from app.services.analysis.service import validate_plan
from app.services.analysis.types import LogicalType
from tests.conftest import make_settings

DATASET_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
VERSION_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
USER_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")

SALES_COLUMNS = [
    ("order_id", "int64"),
    ("order_date", "date32[day]"),
    ("region", "string"),
    ("product_category", "string"),
    ("revenue", "double"),
]
REVENUE_BY_CATEGORY: dict[str, Any] = {
    "group_by": [{"column": "product_category"}],
    "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
    "order_by": [{"field": "revenue", "direction": "desc"}],
}


def sales_context() -> DatasetContext:
    return DatasetContext(
        dataset_id=DATASET_ID,
        dataset_name="sales",
        version_id=VERSION_ID,
        version_number=1,
        row_count=5,
        column_count=len(SALES_COLUMNS),
        columns=[ColumnContext(name=n, dtype=d, logical_type="string") for n, d in SALES_COLUMNS],
        profile_available=True,
    )


def category_result() -> AnalysisResult:
    return AnalysisResult(
        columns=[
            ResultColumn(name="product_category", type=LogicalType.STRING),
            ResultColumn(name="revenue", type=LogicalType.FLOAT),
        ],
        rows=[["Games", 179.97], ["Books", 52.5], ["Toys", 20.0]],
        row_count=3,
        truncated=False,
        row_limit=1000,
        query=QueryInfo(sql='SELECT ... FROM "dataset"', parameters={"p1": 1001}),
        execution=ExecutionInfo(
            dataset_id=DATASET_ID,
            version_id=VERSION_ID,
            version_number=1,
            mode="aggregate",
            duration_ms=1.0,
        ),
    )


class FakeContextTool:
    def __init__(
        self, context: DatasetContext | None = None, error: Exception | None = None
    ) -> None:
        self.context = context or sales_context()
        self.error = error
        self.calls: list[DatasetContextInput] = []

    def __call__(self, request: DatasetContextInput) -> DatasetContext:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.context


class FakeExecutionTool:
    def __init__(
        self, result: AnalysisResult | None = None, error: Exception | None = None
    ) -> None:
        self.result = result or category_result()
        self.error = error
        self.calls: list[AnalysisExecutionInput] = []

    def __call__(self, request: AnalysisExecutionInput) -> AnalysisResult:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.result


class ScriptedPlanner:
    """Returns (or raises) the scripted outputs in order; records every request."""

    name = "scripted"

    def __init__(self, *outputs: Any) -> None:
        self.outputs = list(outputs)
        self.requests: list[PlanningRequest] = []

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        self.requests.append(request)
        output = self.outputs[min(len(self.requests), len(self.outputs)) - 1]
        if isinstance(output, Exception):
            raise output
        if isinstance(output, dict):
            return AnalysisPlan.model_validate(output)
        return output  # type: ignore[no-any-return]  # deliberately anything (e.g. SQL text)


def schema_validator(plan: AnalysisPlan, column_schema: list[dict[str, str]]) -> list[PlanIssue]:
    return validate_plan(plan, column_schema, make_settings())


def run_workflow(
    *,
    planner: Any = None,
    context_tool: FakeContextTool | None = None,
    execution_tool: FakeExecutionTool | None = None,
    max_planning_attempts: int = 1,
    question: str = "total revenue by category",
    **components: Any,  # router / report_writer / llm_calls
) -> WorkflowState:
    context = WorkflowContext(
        dataset_context_tool=context_tool or FakeContextTool(),
        execution_tool=execution_tool or FakeExecutionTool(),
        planner=planner or ScriptedPlanner(REVENUE_BY_CATEGORY),
        validate_plan=schema_validator,
        max_planning_attempts=max_planning_attempts,
        clock=lambda: dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        **components,
    )
    return AnalysisWorkflow(context).run(
        owner_id=USER_ID, dataset_id=DATASET_ID, question=question, request_id="req-1"
    )


def run_llm_workflow(
    provider: LLMProvider,
    *,
    max_planning_attempts: int = 2,
    narrative: bool = True,
    context_tool: FakeContextTool | None = None,
    execution_tool: FakeExecutionTool | None = None,
    question: str = "total revenue by category",
    **extra: Any,  # e.g. tracer (Phase 8)
) -> WorkflowState:
    """The production wiring (build_agent_components) around a scripted provider."""
    components = build_agent_components(
        make_settings(agent_report_narrative=narrative), provider=provider
    )
    return run_workflow(
        planner=components.planner,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        context_tool=context_tool,
        execution_tool=execution_tool,
        max_planning_attempts=max_planning_attempts,
        question=question,
        **extra,
    )


def plan_reply(plan: dict[str, Any]) -> dict[str, Any]:
    return {"decision": "plan", "plan": plan, "reason": None}


ROUTE_ANALYSIS: dict[str, Any] = {"intent": "analysis", "reason": "A grouped total."}
GOOD_NARRATIVE: dict[str, Any] = {
    "summary": "Revenue was highest for Games at 179.97 and lowest for Toys at 20.00.",
    "key_points": ["Books generated 52.50.", "The analysis returned 3 groups."],
    "caveats": [],
}
