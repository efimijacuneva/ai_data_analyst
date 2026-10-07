"""Shares, growth and correlation in the agent layer: labels, the correlation strength
scale, the warnings derived from computed values, key metrics, the chart choice, and the
grounding rule that allows correlation wording only for a computed correlation."""

from collections.abc import Sequence
from typing import Any

import pytest

from app.agents.analysis_notes import (
    CORRELATION_CAVEAT,
    correlation_strength,
    describe_output,
    result_notes,
)
from app.agents.grounding import FactVocabulary, check_grounding
from app.agents.report import key_metrics
from app.agents.visualization import plan_visualization
from app.llm.providers.fake import FakeLLMProvider
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult, ResultColumn
from app.services.analysis.types import LogicalType
from tests.agent_fakes import (
    ROUTE_ANALYSIS,
    FakeExecutionTool,
    category_result,
    plan_reply,
    run_llm_workflow,
)

F, INT, S = LogicalType.FLOAT, LogicalType.INTEGER, LogicalType.STRING
Y2024 = {"column": "order_date", "op": "between", "low": "2024-01-01", "high": "2024-12-31"}
Y2025 = {"column": "order_date", "op": "between", "low": "2025-01-01", "high": "2025-12-31"}
GROWTH: dict[str, Any] = {
    "aggregations": [
        {"function": "sum", "column": "revenue", "alias": "rev_2024", "filters": [Y2024]},
        {"function": "sum", "column": "revenue", "alias": "rev_2025", "filters": [Y2025]},
    ],
    "measures": [
        {"kind": "difference", "alias": "change", "value": "rev_2025", "baseline": "rev_2024"},
        {"kind": "percent_change", "alias": "growth", "value": "rev_2025", "baseline": "rev_2024"},
    ],
}
SHARE: dict[str, Any] = {
    "group_by": [{"column": "product_category"}],
    "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
    "measures": [{"kind": "share_of_total", "alias": "share", "of": "revenue"}],
}
CORRELATION: dict[str, Any] = {
    "aggregations": [
        {"function": "correlation", "column": "revenue", "other_column": "order_id", "alias": "r"}
    ]
}


def _plan(data: dict[str, Any]) -> AnalysisPlan:
    return AnalysisPlan.model_validate(data)


def _result(columns: Sequence[tuple[str, LogicalType, str | None]], rows: list[list[Any]]) -> Any:
    return AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "columns": [
                ResultColumn.model_validate({"name": n, "type": t, "unit": u})
                for n, t, u in columns
            ],
            "rows": rows,
            "row_count": len(rows),
        }
    )


GROWTH_COLUMNS = [
    ("rev_2024", F, None),
    ("rev_2025", F, None),
    ("change", F, None),
    ("growth", F, "percent"),
]
SHARE_COLUMNS = [("product_category", S, None), ("revenue", F, None), ("share", F, "percent")]


# --- labels and the strength scale ---------------------------------------------------------------


def test_every_computed_output_has_a_readable_label() -> None:
    growth = _plan(GROWTH)
    ratio = _plan(
        {
            "aggregations": GROWTH["aggregations"],
            "measures": [
                {
                    "kind": "ratio",
                    "alias": "p",
                    "numerator": "rev_2025",
                    "denominator": "rev_2024",
                    "percent": True,
                },
                {"kind": "ratio", "alias": "x", "numerator": "rev_2025", "denominator": "rev_2024"},
            ],
        }
    )

    assert describe_output(growth, "rev_2024") == "sum of revenue (rev_2024)"
    assert describe_output(growth, "change") == "difference: rev_2025 minus rev_2024"
    assert describe_output(growth, "growth") == "change from rev_2024 to rev_2025 (%)"
    assert describe_output(ratio, "p") == "rev_2025 as % of rev_2024"
    assert describe_output(ratio, "x") == "ratio of rev_2025 to rev_2024"
    assert describe_output(_plan(SHARE), "share") == "share of total sum of revenue (%)"
    assert describe_output(_plan(SHARE), "revenue") == "sum of revenue"  # unchanged wording
    correlation = _plan(CORRELATION)
    assert describe_output(correlation, "r") == "correlation of revenue and order_id"
    assert describe_output(correlation, "r_pairs") == (
        "complete pairs for the correlation of revenue and order_id"
    )
    assert describe_output(correlation, "not_an_output") == "not_an_output"


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (0.95, "strong positive"),
        (0.5, "strong positive"),
        (0.49, "moderate positive"),
        (-0.3, "moderate negative"),
        (0.29, "weak positive"),
        (-0.1, "weak negative"),
        (0.09, "negligible"),
        (0, "negligible"),
        (None, "undefined"),
        ("x", "undefined"),
        (True, "undefined"),
    ],
)
def test_correlation_strength_scale(value: Any, label: str) -> None:
    assert correlation_strength(value) == label


# --- notes on computed values --------------------------------------------------------------------


def test_plain_plans_get_no_notes() -> None:
    assert (
        result_notes(
            _plan({"aggregations": [{"function": "count", "alias": "n"}]}),
            _result([("n", INT, None)], [[3]]),
        )
        == []
    )


def test_a_missing_baseline_and_a_negative_one_are_explained() -> None:
    missing = result_notes(_plan(GROWTH), _result(GROWTH_COLUMNS, [[None, 150.0, None, None]]))
    negative = result_notes(_plan(GROWTH), _result(GROWTH_COLUMNS, [[-10.0, 5.0, 15.0, 150.0]]))

    assert missing == [
        "Could not compute difference: rev_2025 minus rev_2024: a compared value was missing "
        "(no matching rows).",
        "Could not compute change from rev_2024 to rev_2025 (%): the baseline was zero or missing.",
    ]
    assert negative == [
        "The baseline rev_2024 is negative; the change is relative to its absolute value."
    ]


def test_grouped_notes_count_the_affected_groups() -> None:
    plan = _plan({**GROWTH, "group_by": [{"column": "region"}]})
    columns = [("region", S, None), *GROWTH_COLUMNS]

    notes = result_notes(
        plan,
        _result(
            columns,
            [
                ["North", 0.0, 5.0, 5.0, None],
                ["South", -2.0, 1.0, 3.0, 150.0],
                ["East", 1.0, 2.0, 1.0, 100.0],
            ],
        ),
    )

    assert notes == [
        "Could not compute change from rev_2024 to rev_2025 (%) for 1 of 3 groups: the baseline "
        "was zero or missing.",
        "The baseline rev_2024 is negative in 1 of 3 groups; the change is relative to its "
        "absolute value.",
    ]


def test_shares_over_known_groups_say_so() -> None:
    plan = _plan(
        {**SHARE, "filters": [{"column": "product_category", "op": "is_not_null"}], "limit": 2}
    )

    notes = result_notes(plan, _result(SHARE_COLUMNS, [["Games", 180.0, 60.0]]))

    assert notes == ["Shares are of the total over rows with a known 'product_category'."]


def test_correlation_notes() -> None:
    plan = _plan(CORRELATION)
    columns = [("r", F, None), ("r_pairs", INT, None)]

    assert result_notes(plan, _result(columns, [[0.8, 500]])) == [CORRELATION_CAVEAT]
    assert result_notes(plan, _result(columns, [[0.8, 6]])) == [
        "The correlation of revenue and order_id is based on only 6 complete pairs; treat it "
        "with caution.",
        CORRELATION_CAVEAT,
    ]
    assert result_notes(plan, _result(columns, [[None, 1]])) == [
        "The correlation of revenue and order_id is undefined: fewer than two complete pairs, "
        "or a column that does not vary.",
        CORRELATION_CAVEAT,
    ]
    assert "cause" not in CORRELATION_CAVEAT  # the grounding check rejects causal words


# --- key metrics and charts ----------------------------------------------------------------------


def test_single_row_key_metrics_include_measures_and_the_correlation_strength() -> None:
    growth = key_metrics(_plan(GROWTH), _result(GROWTH_COLUMNS, [[40.0, 150.0, 110.0, 275.0]]))
    correlation = key_metrics(
        _plan(CORRELATION), _result([("r", F, None), ("r_pairs", INT, None)], [[-0.42, 300]])
    )

    assert [(m.label, m.value) for m in growth] == [
        ("sum of revenue (rev_2024)", 40.0),
        ("sum of revenue (rev_2025)", 150.0),
        ("difference: rev_2025 minus rev_2024", 110.0),
        ("change from rev_2024 to rev_2025 (%)", 275.0),
    ]
    assert [(m.label, m.value, m.field) for m in correlation] == [
        ("correlation of revenue and order_id", -0.42, "r"),
        ("Strength of the correlation of revenue and order_id", "moderate negative", "r"),
        ("complete pairs for the correlation of revenue and order_id", 300, "r_pairs"),
    ]


def test_grouped_key_metrics_lead_with_the_measure() -> None:
    metrics = key_metrics(
        _plan(SHARE), _result(SHARE_COLUMNS, [["Games", 180.0, 70.0], ["Toys", 20.0, 30.0]])
    )

    assert [(m.label, m.value, m.group) for m in metrics] == [
        ("Groups returned", 2, None),
        ("Highest share of total sum of revenue (%)", 70.0, {"product_category": "Games"}),
        ("Lowest share of total sum of revenue (%)", 30.0, {"product_category": "Toys"}),
    ]


def test_the_chart_plots_the_measure_and_never_a_pair_count_as_a_category() -> None:
    share = plan_visualization(
        _plan(SHARE), _result(SHARE_COLUMNS, [["Games", 180.0, 70.0], ["Toys", 20.0, 30.0]])
    )
    grouped_correlation = plan_visualization(
        _plan({**CORRELATION, "group_by": [{"column": "region"}]}),
        _result(
            [("region", S, None), ("r", F, None), ("r_pairs", INT, None)],
            [["North", 0.5, 40], ["South", 0.2, 35]],
        ),
    )
    single = plan_visualization(
        _plan(GROWTH), _result(GROWTH_COLUMNS, [[40.0, 150.0, 110.0, 275.0]])
    )

    assert (share.chart_type, share.x, share.y) == ("bar", "product_category", ["share"])
    assert share.title == "share of total sum of revenue (%) by product_category"
    assert (grouped_correlation.x, grouped_correlation.y) == ("region", ["r"])
    assert single.chart_type == "table"


# --- grounding: correlation wording only for a computed correlation ------------------------------


def test_the_grounding_exception_is_narrow() -> None:
    vocabulary = FactVocabulary.from_facts({"r": 0.8, "pairs": 500})
    claims = [
        "Revenue is strongly correlated with order_id at 0.8.",
        "Revenue rises because of order_id.",
    ]

    allowed = check_grounding(claims, vocabulary, allow_correlation=True)
    refused = check_grounding(claims, vocabulary)

    assert [(i.kind, i.text) for i in allowed] == [("unsupported_claim", "because")]
    assert [(i.kind, i.text) for i in refused] == [
        ("unsupported_claim", "correlated"),
        ("unsupported_claim", "because"),
    ]


def _narrated(plan: dict[str, Any], result: Any, narrative: dict[str, Any]) -> Any:
    fake = FakeLLMProvider(
        script={"route": [ROUTE_ANALYSIS], "plan": [plan_reply(plan)], "report": [narrative]}
    )
    state = run_llm_workflow(fake, execution_tool=FakeExecutionTool(result))
    assert state.status == "succeeded"
    assert state.report_data is not None
    return state.report_data.narrative


CORRELATION_RESULT = [("r", F, None), ("r_pairs", INT, None)]
CORRELATION_STORY = {
    "summary": "The correlation of revenue and order_id is 0.8 over 500 complete pairs.",
    "key_points": ["The strength is strong positive."],
    "caveats": ["A correlation is not evidence that one changes the other."],
}


def test_a_computed_correlation_can_be_described() -> None:
    narrative = _narrated(CORRELATION, _result(CORRELATION_RESULT, [[0.8, 500]]), CORRELATION_STORY)

    assert (narrative.source, narrative.grounding) == ("llm", "passed")


def test_correlation_wording_without_a_computed_correlation_is_rejected() -> None:
    sums = {
        "aggregations": [
            {"function": "sum", "column": "revenue", "alias": "r"},
            {"function": "count", "alias": "r_pairs"},
        ]
    }

    narrative = _narrated(sums, _result(CORRELATION_RESULT, [[0.8, 500]]), CORRELATION_STORY)

    assert narrative.source == "fact_only"
    assert {i.kind for i in narrative.rejected_issues} == {"unsupported_claim"}


def test_a_causal_reading_of_a_correlation_is_rejected() -> None:
    causal = {**CORRELATION_STORY, "key_points": ["Revenue rises because order_id rises."]}

    narrative = _narrated(CORRELATION, _result(CORRELATION_RESULT, [[0.8, 500]]), causal)

    assert narrative.source == "fact_only"
    assert [i.text for i in narrative.rejected_issues] == ["because"]


def test_a_share_the_model_computed_itself_is_rejected() -> None:
    invented = {"summary": "Games made up 90% of revenue.", "key_points": [], "caveats": []}

    narrative = _narrated(
        SHARE, _result(SHARE_COLUMNS, [["Games", 180.0, 70.0], ["Toys", 20.0, 30.0]]), invented
    )

    assert narrative.source == "fact_only"
    assert [(i.kind, i.text) for i in narrative.rejected_issues] == [("number", "90%")]


def test_a_computed_share_can_be_quoted_as_a_percentage() -> None:
    quoted = {
        "summary": "Games made up 70% of revenue and Toys 30%.",
        "key_points": [],
        "caveats": [],
    }

    narrative = _narrated(
        SHARE, _result(SHARE_COLUMNS, [["Games", 180.0, 70.0], ["Toys", 20.0, 30.0]]), quoted
    )

    assert (narrative.source, narrative.grounding) == ("llm", "passed")


@pytest.mark.parametrize(
    ("plan", "columns", "rows"),
    [
        pytest.param(SHARE, SHARE_COLUMNS, [], id="no groups"),
        pytest.param(
            {
                "group_by": [{"column": "region"}],
                "aggregations": [
                    {"function": "min", "column": "product_category", "alias": "first"}
                ],
            },
            [("region", S, None), ("first", S, None)],
            [["North", "Games"]],
            id="no numeric value",
        ),
        pytest.param(SHARE, SHARE_COLUMNS, [["Games", None, None]], id="every value missing"),
    ],
)
def test_grouped_key_metrics_without_a_usable_value(
    plan: dict[str, Any], columns: list[Any], rows: list[list[Any]]
) -> None:
    metrics = key_metrics(_plan(plan), _result(columns, rows))

    assert [(m.label, m.value) for m in metrics] == [("Groups returned", len(rows))]
