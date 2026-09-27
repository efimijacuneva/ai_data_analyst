"""State model, deterministic planner, visualization spec and report data."""

import datetime as dt
import uuid
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from app.agents.graph import state_types
from app.agents.models import ColumnContext, DatasetContext
from app.agents.planner import (
    DEMO_CATALOG,
    DeterministicPlanner,
    PlanningRequest,
    UnsupportedRequestError,
    demo_planner,
    normalize_question,
)
from app.agents.report import MAX_PREVIEW_ROWS, build_report_data, key_metrics
from app.agents.state import WorkflowState
from app.agents.visualization import (
    SortSpec,
    VisualizationError,
    VisualizationSpec,
    plan_visualization,
    validate_spec,
)
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import (
    AnalysisResult,
    ExecutionInfo,
    QueryInfo,
    ResultColumn,
)
from app.services.analysis.types import LogicalType
from tests.agent_fakes import DATASET_ID, USER_ID, category_result, sales_context

# --- state -------------------------------------------------------------------------------------


def _state(**overrides: Any) -> WorkflowState:
    values: dict[str, Any] = {
        "workflow_id": uuid.uuid4(),
        "user_id": USER_ID,
        "dataset_id": DATASET_ID,
        "user_question": "total revenue by category",
    }
    return WorkflowState.model_validate({**values, **overrides})


def test_state_defaults() -> None:
    state = _state()

    assert (state.status, state.current_step, state.planning_attempts) == ("running", "start", 0)
    assert state.errors == []
    assert state.warnings == []
    assert state.steps == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"user_question": ""},
        {"user_question": "x" * 2001},
        {"user_id": "not-a-uuid"},
        {"status": "hacked"},
        {"route": "shell"},
        {"password": "hunter2"},  # no such field: unknown keys are rejected
        {"jwt": "eyJ..."},
    ],
)
def test_invalid_state_is_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _state(**overrides)


def test_no_state_type_has_a_field_for_secrets() -> None:
    forbidden = ("password", "token", "secret", "jwt", "api_key", "credential", "authorization")
    for model in state_types():
        if issubclass(model, BaseModel):
            for name in model.model_fields:
                assert not any(word in name.lower() for word in forbidden), (model, name)


def test_dataset_context_is_bounded() -> None:
    column: dict[str, Any] = {"name": "c", "dtype": "string", "logical_type": "string"}
    with pytest.raises(ValidationError):
        ColumnContext(**column, top_values=["a"] * 6)
    with pytest.raises(ValidationError):
        ColumnContext(**column, top_values=["x" * 51])
    with pytest.raises(ValidationError):
        DatasetContext(
            dataset_id=DATASET_ID,
            dataset_name="d",
            version_id=DATASET_ID,
            version_number=1,
            row_count=1,
            column_count=501,
            columns=[ColumnContext(**column)] * 501,
            profile_available=False,
        )


def test_maximal_context_stays_small() -> None:
    columns = [
        ColumnContext(
            name=f"column_{i:03d}_" + "n" * 100,
            dtype="string",
            logical_type="string",
            semantic_type="categorical",
            missing_pct=12.5,
            unique_count=1000,
            top_values=["v" * 50] * 5,
            min=None,
            max=None,
        )
        for i in range(500)
    ]
    context = DatasetContext(
        dataset_id=DATASET_ID,
        dataset_name="d",
        version_id=DATASET_ID,
        version_number=1,
        row_count=1_000_000,
        column_count=500,
        columns=columns,
        profile_available=True,
    )

    # Worst case (500 columns, max-length names and values) is still a few hundred KB of
    # metadata, independent of the dataset's row count.
    assert len(context.model_dump_json()) < 400_000


# --- deterministic planner ------------------------------------------------------------------


def _request(question: str) -> PlanningRequest:
    return PlanningRequest(question=question, context=sales_context())


def test_catalog_question_produces_the_registered_plan() -> None:
    plan = demo_planner().create_plan(_request("total revenue by category"))

    assert isinstance(plan, AnalysisPlan)
    assert plan == AnalysisPlan.model_validate(DEMO_CATALOG["total revenue by category"])


@pytest.mark.parametrize(
    "variant",
    [
        "Total Revenue by Category?",
        "  total   revenue by category.  ",
        "TOTAL REVENUE BY CATEGORY!",
    ],
)
def test_normalisation_is_only_case_whitespace_and_punctuation(variant: str) -> None:
    assert normalize_question(variant) == "total revenue by category"
    assert demo_planner().create_plan(_request(variant)).aggregations[0].column == "revenue"


@pytest.mark.parametrize(
    "question",
    [
        "revenue by category",  # a paraphrase: the fake planner does not understand language
        "what's the total revenue per category",
        "total revenue by category; DROP TABLE users",
        "SELECT * FROM users",
        "",
    ],
)
def test_anything_else_is_unsupported(question: str) -> None:
    with pytest.raises(UnsupportedRequestError, match="AGENT_PLANNER=llm"):
        demo_planner().create_plan(_request(question))


def test_every_demo_catalog_entry_is_a_valid_plan() -> None:
    for question, template in DEMO_CATALOG.items():
        assert isinstance(AnalysisPlan.model_validate(template), AnalysisPlan), question


def test_a_malicious_catalog_template_fails_plan_validation() -> None:
    planner = DeterministicPlanner({"q": {"sql": "DROP TABLE users"}})

    with pytest.raises(ValidationError, match=r"extra_forbidden|Extra inputs"):
        planner.create_plan(_request("q"))


def test_planner_is_deterministic_and_ignores_feedback() -> None:
    planner = demo_planner()
    first = planner.create_plan(_request("top customers"))
    second = planner.create_plan(
        PlanningRequest(question="top customers", context=sales_context(), attempt=2)
    )

    assert first == second


# --- visualization spec ------------------------------------------------------------------------


def _result(
    columns: list[tuple[str, LogicalType]], rows: list[list[Any]], mode: str
) -> AnalysisResult:
    return AnalysisResult(
        columns=[ResultColumn(name=n, type=t) for n, t in columns],
        rows=rows,
        row_count=len(rows),
        truncated=False,
        row_limit=1000,
        query=QueryInfo(sql="SELECT 1", parameters={}),
        execution=ExecutionInfo(
            dataset_id=DATASET_ID, version_id=DATASET_ID, version_number=1, mode=mode, duration_ms=1
        ),
    )


def _plan(**plan: Any) -> AnalysisPlan:
    return AnalysisPlan.model_validate(plan)


def test_category_aggregate_is_a_bar_chart_sorted_by_measure() -> None:
    plan = _plan(
        group_by=[{"column": "product_category"}],
        aggregations=[{"function": "sum", "column": "revenue", "alias": "revenue"}],
    )

    spec = plan_visualization(plan, category_result())

    assert (spec.chart_type, spec.x, spec.y) == ("bar", "product_category", ["revenue"])
    assert spec.sort == SortSpec(field="revenue", direction="desc")
    assert spec.title == "sum of revenue by product_category"


def test_explicit_plan_ordering_is_kept() -> None:
    plan = _plan(
        group_by=[{"column": "product_category"}],
        aggregations=[{"function": "sum", "column": "revenue", "alias": "revenue"}],
        order_by=[{"field": "product_category"}],
    )

    assert plan_visualization(plan, category_result()).sort is None


def test_time_bucket_is_a_line_chart_with_series() -> None:
    plan = _plan(
        group_by=[
            {"column": "order_date", "granularity": "month", "alias": "month"},
            {"column": "region"},
        ],
        aggregations=[{"function": "sum", "column": "revenue", "alias": "revenue"}],
    )
    result = _result(
        [
            ("month", LogicalType.DATE),
            ("region", LogicalType.STRING),
            ("revenue", LogicalType.FLOAT),
        ],
        [["2024-01-01", "North", 10.0], ["2024-02-01", "North", 12.0]],
        "aggregate",
    )

    spec = plan_visualization(plan, result)

    assert (spec.chart_type, spec.x, spec.y, spec.series) == (
        "line",
        "month",
        ["revenue"],
        "region",
    )
    assert spec.sort == SortSpec(field="month", direction="asc")


def test_overall_aggregate_empty_result_and_rows() -> None:
    overall = _plan(aggregations=[{"function": "avg", "column": "revenue", "alias": "aov"}])
    rows_plan = _plan(select=["a", "b"], limit=50)

    kpi = plan_visualization(overall, _result([("aov", LogicalType.FLOAT)], [[42.0]], "aggregate"))
    empty = plan_visualization(overall, _result([("aov", LogicalType.FLOAT)], [], "aggregate"))
    scatter = plan_visualization(
        rows_plan,
        _result([("a", LogicalType.INTEGER), ("b", LogicalType.FLOAT)], [[1, 2.0]], "rows"),
    )
    histogram = plan_visualization(
        _plan(select=["a"], limit=50),
        _result([("a", LogicalType.FLOAT)], [[float(i)] for i in range(20)], "rows"),
    )
    table = plan_visualization(
        _plan(select=["name"], limit=5), _result([("name", LogicalType.STRING)], [["x"]], "rows")
    )

    assert [s.chart_type for s in (kpi, empty, scatter, histogram, table)] == [
        "table", "table", "scatter", "histogram", "table",
    ]  # fmt: skip
    assert (scatter.x, scatter.y) == ("a", ["b"])


@pytest.mark.parametrize(
    "spec",
    [
        {"chart_type": "custom", "title": "t", "rationale": "r"},
        {"chart_type": "bar", "title": "t", "rationale": "r", "x": "a"},  # no y
        {"chart_type": "histogram", "title": "t", "rationale": "r", "x": "a", "y": ["b"]},
        {"chart_type": "table", "title": "t", "rationale": "r", "javascript": "alert(1)"},
        {"chart_type": "table", "title": "t", "rationale": "r", "renderer": "<script>"},
        {"chart_type": "table", "title": "x" * 201, "rationale": "r"},
        {"chart_type": "bar", "title": "t", "rationale": "r", "x": "a", "y": ["b"] * 6},
    ],
)
def test_invalid_specs_are_rejected(spec: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        VisualizationSpec.model_validate(spec)


def test_spec_fields_must_exist_and_fit_the_result() -> None:
    result = category_result()
    unknown = VisualizationSpec(chart_type="bar", title="t", rationale="r", x="nope", y=["revenue"])
    text_axis = VisualizationSpec(
        chart_type="bar", title="t", rationale="r", x="revenue", y=["product_category"]
    )

    with pytest.raises(VisualizationError, match="unknown result field"):
        validate_spec(unknown, result)
    with pytest.raises(VisualizationError, match="non-numeric"):
        validate_spec(text_axis, result)


def test_spec_schema_has_no_code_carrying_fields() -> None:
    fields = set(VisualizationSpec.model_json_schema()["properties"])

    assert fields == {"chart_type", "title", "x", "y", "series", "sort", "limit", "rationale"}


# --- report data -------------------------------------------------------------------------------


def test_grouped_key_metrics_name_the_groups() -> None:
    plan = _plan(
        group_by=[{"column": "product_category"}],
        aggregations=[{"function": "sum", "column": "revenue", "alias": "revenue"}],
    )

    metrics = key_metrics(plan, category_result())

    assert [(m.label, m.value, m.group) for m in metrics] == [
        ("Groups returned", 3, None),
        ("Highest sum of revenue", 179.97, {"product_category": "Games"}),
        ("Lowest sum of revenue", 20.0, {"product_category": "Toys"}),
    ]


def test_overall_key_metrics_are_the_aggregates() -> None:
    plan = _plan(
        aggregations=[
            {"function": "avg", "column": "revenue", "alias": "aov"},
            {"function": "count", "alias": "orders"},
        ]
    )
    result = _result(
        [("aov", LogicalType.FLOAT), ("orders", LogicalType.INTEGER)], [[42.5, 10]], "aggregate"
    )

    assert [(m.label, m.value) for m in key_metrics(plan, result)] == [
        ("avg of revenue", 42.5),
        ("count of rows", 10),
    ]


def test_report_preview_is_bounded_and_carries_provenance() -> None:
    plan = _plan(select=["n"], limit=100)
    result = _result([("n", LogicalType.INTEGER)], [[i] for i in range(100)], "rows")

    report = build_report_data(
        question="q",
        context=sales_context(),
        plan=plan,
        result=result,
        visualization=None,
        warnings=["w"],
        workflow_id=uuid.uuid4(),
        request_id="req",
        planner="deterministic",
        steps=[],
        generated_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )

    assert report.result is not None
    assert len(report.result.preview_rows) == MAX_PREVIEW_ROWS
    assert report.result.row_count == 100
    assert report.provenance.sql == "SELECT 1"
    assert report.provenance.planner == "deterministic"
    assert report.key_metrics[0].value == 100
