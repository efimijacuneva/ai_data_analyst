"""Answer rules applied to a valid plan: top-N groups never include a missing group key, and
the result says so whenever missing keys were excluded, whoever wrote the filter."""

import datetime as dt
from typing import Any

import pytest

from app.agents.nodes import WorkflowContext
from app.agents.plan_rules import exclude_missing_group_keys, missing_group_note
from app.agents.workflow import AnalysisWorkflow
from app.services.analysis.errors import PlanIssue
from app.services.analysis.plan import MAX_FILTERS, AnalysisPlan
from app.services.analysis.results import AnalysisResult, ResultColumn
from app.services.analysis.service import validate_plan
from app.services.analysis.types import LogicalType
from tests.agent_fakes import (
    DATASET_ID,
    USER_ID,
    FakeContextTool,
    FakeExecutionTool,
    ScriptedPlanner,
    category_result,
    run_workflow,
)
from tests.conftest import make_settings

AVG_BY_REGION: dict[str, Any] = {
    "group_by": [{"column": "region"}],
    "aggregations": [{"function": "avg", "column": "revenue", "alias": "avg_revenue"}],
    "order_by": [{"field": "avg_revenue", "direction": "desc"}],
}
TOP_REGION: dict[str, Any] = {**AVG_BY_REGION, "limit": 1}
NOT_NULL_REGION = {"column": "region", "op": "is_not_null"}
# The live case: the planner itself wrote the filter (the planner prompt asks for it).
TOP_REGION_FILTERED_BY_PLANNER: dict[str, Any] = {**TOP_REGION, "filters": [NOT_NULL_REGION]}
NOTE = "Rows with a missing 'region' were excluded from this top-N result."


def _region_result() -> AnalysisResult:
    return AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "columns": [
                ResultColumn(name="region", type=LogicalType.STRING),
                ResultColumn(name="avg_revenue", type=LogicalType.FLOAT),
            ],
            "rows": [["North", 129.25], ["Central", 123.26]],
            "row_count": 2,
        }
    )


def _plan(data: dict[str, Any]) -> AnalysisPlan:
    return AnalysisPlan.model_validate(data)


def _filters(plan: AnalysisPlan) -> list[dict[str, Any]]:
    return [f.model_dump(mode="json") for f in plan.filters]


# --- adjusting the plan ------------------------------------------------------------------------


def test_a_top_n_plan_over_groups_excludes_the_missing_group() -> None:
    adjusted = exclude_missing_group_keys(_plan(TOP_REGION))

    assert _filters(adjusted) == [NOT_NULL_REGION]
    # Everything else is exactly what the planner wrote.
    assert adjusted.model_copy(update={"filters": []}) == _plan(TOP_REGION)


@pytest.mark.parametrize(
    "plan",
    [
        pytest.param(AVG_BY_REGION, id="breakdown without a limit keeps the missing group"),
        pytest.param(
            {"aggregations": [{"function": "sum", "column": "revenue", "alias": "t"}], "limit": 1},
            id="overall aggregate: no groups",
        ),
        pytest.param(
            {"select": ["region"], "order_by": [{"field": "revenue"}], "limit": 5},
            id="row query with a limit",
        ),
        pytest.param(
            {**TOP_REGION, "filters": [{"column": "region", "op": "is_null"}]},
            id="the plan asks for the missing group explicitly",
        ),
        pytest.param(
            {**TOP_REGION, "filters": [{"column": "region", "op": "eq", "value": "North"}]},
            id="a filter on the key already excludes missing values",
        ),
        pytest.param(TOP_REGION_FILTERED_BY_PLANNER, id="the planner already wrote the filter"),
    ],
)
def test_other_plans_are_not_adjusted(plan: dict[str, Any]) -> None:
    original = _plan(plan)

    assert exclude_missing_group_keys(original) == original


def test_every_unfiltered_group_key_is_covered_once() -> None:
    plan = _plan(
        {
            "filters": [{"column": "product_category", "op": "ne", "value": "Toys"}],
            "group_by": [
                {"column": "region"},
                {"column": "order_date", "granularity": "month"},
                {"column": "product_category"},
                {"column": "region", "alias": "region_again"},
            ],
            "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
            "limit": 3,
        }
    )

    adjusted = exclude_missing_group_keys(plan)

    assert _filters(adjusted) == [
        {"column": "product_category", "op": "ne", "value": "Toys"},
        NOT_NULL_REGION,
        {"column": "order_date", "op": "is_not_null"},
    ]
    # The note names exactly the keys whose missing values are excluded by is_not_null.
    assert missing_group_note(adjusted) == [
        "Rows with a missing 'region', 'order_date' were excluded from this top-N result."
    ]


def test_a_plan_at_the_filter_limit_is_kept_as_planned() -> None:
    at_limit = {
        **TOP_REGION,
        "filters": [{"column": "revenue", "op": "gt", "value": i} for i in range(MAX_FILTERS)],
    }
    plan = _plan(at_limit)

    assert exclude_missing_group_keys(plan) == plan
    assert missing_group_note(plan) == []


# --- the note ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("plan", "note"),
    [
        pytest.param(TOP_REGION_FILTERED_BY_PLANNER, [NOTE], id="filter written by the planner"),
        pytest.param(
            {**TOP_REGION_FILTERED_BY_PLANNER, "limit": None},
            [],
            id="a breakdown is not a top-N result",
        ),
        pytest.param(TOP_REGION, [], id="no filter: nothing excluded (yet)"),
        pytest.param(
            {**TOP_REGION, "filters": [{"column": "region", "op": "eq", "value": "North"}]},
            [],
            id="an equality filter is not a missing-value exclusion",
        ),
        pytest.param(
            {**TOP_REGION, "filters": [{"column": "revenue", "op": "is_not_null"}]},
            [],
            id="is_not_null on a measure, not a group key",
        ),
    ],
)
def test_missing_group_note(plan: dict[str, Any], note: list[str]) -> None:
    assert missing_group_note(_plan(plan)) == note


# --- in the workflow ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "planned",
    [
        pytest.param(TOP_REGION, id="filter added by the rule"),
        pytest.param(TOP_REGION_FILTERED_BY_PLANNER, id="filter written by the planner"),
    ],
)
def test_the_validated_plan_excludes_missing_keys_and_the_result_says_so(
    planned: dict[str, Any],
) -> None:
    """Regression: the note was missing when the planner had written the filter itself."""
    execution = FakeExecutionTool(_region_result())

    state = run_workflow(planner=ScriptedPlanner(planned), execution_tool=execution)

    assert state.status == "succeeded"
    [call] = execution.calls
    assert _filters(call.plan) == [NOT_NULL_REGION]  # what runs is what is shown
    assert state.analysis_plan == call.plan
    assert state.warnings.count(NOTE) == 1
    assert state.report_data is not None
    assert NOTE in state.report_data.warnings


def test_a_breakdown_runs_exactly_as_planned() -> None:
    execution = FakeExecutionTool(_region_result())

    state = run_workflow(planner=ScriptedPlanner(AVG_BY_REGION), execution_tool=execution)

    assert state.status == "succeeded"
    assert execution.calls[0].plan == _plan(AVG_BY_REGION)
    assert not any("missing" in warning for warning in state.warnings)


def test_an_adjusted_plan_that_fails_validation_falls_back_to_the_planned_one() -> None:
    # The planned plan uses exactly the operation budget; the added filter would exceed it.
    budget = _plan(TOP_REGION).operation_count
    settings = make_settings(analysis_max_plan_operations=budget)

    def validator(plan: AnalysisPlan, column_schema: list[dict[str, str]]) -> list[PlanIssue]:
        return validate_plan(plan, column_schema, settings)

    execution = FakeExecutionTool(_region_result())
    context = WorkflowContext(
        dataset_context_tool=FakeContextTool(),
        execution_tool=execution,
        planner=ScriptedPlanner(TOP_REGION),
        validate_plan=validator,
        max_planning_attempts=1,
        clock=lambda: dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )

    state = AnalysisWorkflow(context).run(
        owner_id=USER_ID, dataset_id=DATASET_ID, question="top region", request_id="req-1"
    )

    assert state.status == "succeeded"
    assert execution.calls[0].plan == _plan(TOP_REGION)
    assert NOTE not in state.warnings  # nothing was excluded, so nothing is claimed
