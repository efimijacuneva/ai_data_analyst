"""Shares, differences, growth and correlation: conditional aggregation, post-aggregation
measures and the correlation aggregate. Exact SQL, validation, and real DuckDB results
checked against plain Python (including property-based cases)."""

import datetime as dt
import math
import statistics
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.services.analysis.compiler import CompiledQuery, CompilerLimits, compile_plan
from app.services.analysis.errors import InvalidPlanError
from app.services.analysis.executor import ExecutionLimits, execute
from app.services.analysis.plan import MAX_AGGREGATION_FILTERS, MAX_MEASURES, AnalysisPlan
from app.services.analysis.results import ResultColumn, result_columns, result_rows
from app.services.analysis.types import DatasetSchema

LIMITS = CompilerLimits(max_result_rows=100, max_result_columns=50, max_plan_operations=50)
EXEC = ExecutionLimits(timeout_seconds=10, memory_limit_mb=256, threads=2)
EVIL = 'x"; DROP TABLE users; --'

TABLE = pa.table(
    {
        "category": pa.array(["A", "A", "B", "B", "C", None]),
        "year_date": pa.array(
            [
                dt.date(2024, 3, 1),
                dt.date(2025, 3, 1),
                dt.date(2024, 6, 1),
                dt.date(2025, 6, 1),
                dt.date(2025, 9, 1),
                dt.date(2025, 1, 1),
            ]
        ),
        "revenue": pa.array([10.0, 15.0, 30.0, 30.0, 5.0, 100.0]),
        "units": pa.array([1, 2, 3, 4, 5, None], pa.int64()),
        "flat": pa.array([7.0, 7.0, 7.0, 7.0, 7.0, 7.0]),
        "label": pa.array(["p", "q", "r", "s", "t", "u"]),
        EVIL: pa.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0]),
    }
)
SCHEMA = DatasetSchema.from_column_schema(
    [{"name": f.name, "dtype": str(f.type)} for f in TABLE.schema]
)
Y2024 = {"column": "year_date", "op": "between", "low": "2024-01-01", "high": "2024-12-31"}
Y2025 = {"column": "year_date", "op": "between", "low": "2025-01-01", "high": "2025-12-31"}
REV_2024 = {"function": "sum", "column": "revenue", "alias": "rev_2024", "filters": [Y2024]}
REV_2025 = {"function": "sum", "column": "revenue", "alias": "rev_2025", "filters": [Y2025]}


def compile_(plan: dict[str, Any]) -> CompiledQuery:
    return compile_plan(AnalysisPlan.model_validate(plan), SCHEMA, LIMITS)


def issues(plan: dict[str, Any], limits: CompilerLimits = LIMITS) -> list[tuple[str, str]]:
    with pytest.raises(InvalidPlanError) as info:
        compile_plan(AnalysisPlan.model_validate(plan), SCHEMA, limits)
    return [(i.path, i.code) for i in info.value.issues]


def run(plan: dict[str, Any], table: Any = TABLE) -> tuple[list[ResultColumn], list[list[Any]]]:
    schema = DatasetSchema.from_column_schema(
        [{"name": f.name, "dtype": str(f.type)} for f in table.schema]
    )
    query = compile_plan(AnalysisPlan.model_validate(plan), schema, LIMITS)
    raw = execute(query, table.select(list(query.source_columns)), EXEC)
    return result_columns(raw.table.schema, query.output_units), result_rows(raw.table)


# --- compiled SQL --------------------------------------------------------------------------------


def test_conditional_aggregation_binds_its_own_filters() -> None:
    query = compile_(
        {
            "aggregations": [
                REV_2024,
                {
                    "function": "count",
                    "alias": "orders",
                    "filters": [{"column": "category", "op": "eq", "value": "A"}],
                },
            ]
        }
    )

    assert query.sql == (
        'SELECT sum("revenue") FILTER (WHERE "year_date" BETWEEN $p1 AND $p2) AS "rev_2024", '
        'count(*) FILTER (WHERE "category" = $p3) AS "orders" FROM "dataset"\nLIMIT $p4'
    )
    assert query.parameters == {
        "p1": dt.date(2024, 1, 1),
        "p2": dt.date(2024, 12, 31),
        "p3": "A",
        "p4": 101,
    }
    assert query.output_units == {}


def test_ratio_difference_and_growth_are_computed_in_sql_with_zero_guards() -> None:
    query = compile_(
        {
            "aggregations": [REV_2024, REV_2025],
            "measures": [
                {
                    "kind": "difference",
                    "alias": "change",
                    "value": "rev_2025",
                    "baseline": "rev_2024",
                },
                {
                    "kind": "percent_change",
                    "alias": "growth",
                    "value": "rev_2025",
                    "baseline": "rev_2024",
                },
                {
                    "kind": "ratio",
                    "alias": "share",
                    "numerator": "rev_2024",
                    "denominator": "rev_2025",
                    "percent": True,
                },
                {
                    "kind": "ratio",
                    "alias": "times",
                    "numerator": "rev_2025",
                    "denominator": "rev_2024",
                },
            ],
        }
    )

    v24 = 'CAST(sum("revenue") FILTER (WHERE "year_date" BETWEEN $p1 AND $p2) AS DOUBLE)'
    v25 = 'CAST(sum("revenue") FILTER (WHERE "year_date" BETWEEN $p3 AND $p4) AS DOUBLE)'
    assert f'{v25} - {v24} AS "change"' in query.sql
    assert f'({v25} - {v24}) / NULLIF(abs({v24}), 0) * 100 AS "growth"' in query.sql
    assert f'{v24} / NULLIF({v25}, 0) * 100 AS "share"' in query.sql
    assert f'{v25} / NULLIF({v24}, 0) AS "times"' in query.sql
    assert query.output_columns == ("rev_2024", "rev_2025", "change", "growth", "share", "times")
    assert query.output_units == {"growth": "percent", "share": "percent"}


def test_share_of_total_is_a_window_over_the_groups() -> None:
    query = compile_(
        {
            "group_by": [{"column": "category"}],
            "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
            "measures": [{"kind": "share_of_total", "alias": "revenue_share", "of": "revenue"}],
            "order_by": [{"field": "revenue_share", "direction": "desc"}],
            "limit": 2,
        }
    )

    assert (
        'CAST(sum("revenue") AS DOUBLE) / NULLIF(sum(CAST(sum("revenue") AS DOUBLE)) OVER (), 0) '
        '* 100 AS "revenue_share"'
    ) in query.sql
    assert 'ORDER BY "revenue_share" DESC NULLS LAST' in query.sql
    assert query.output_units == {"revenue_share": "percent"}


def test_correlation_adds_its_pair_count() -> None:
    query = compile_(
        {
            "aggregations": [
                {
                    "function": "correlation",
                    "column": "revenue",
                    "other_column": "units",
                    "alias": "r",
                    "filters": [Y2025],
                },
            ]
        }
    )

    assert query.sql.startswith(
        'SELECT corr("revenue", "units") FILTER (WHERE "year_date" BETWEEN $p1 AND $p2) AS "r", '
        'regr_count("revenue", "units") FILTER (WHERE "year_date" BETWEEN $p1 AND $p2) '
        'AS "r_pairs"'
    )
    assert query.output_columns == ("r", "r_pairs")
    assert AnalysisPlan.model_validate(
        {
            "aggregations": [
                {
                    "function": "correlation",
                    "column": "revenue",
                    "other_column": "units",
                    "alias": "r",
                },
                {"function": "count", "alias": "n"},
            ],
            "measures": [{"kind": "ratio", "alias": "x", "numerator": "n", "denominator": "r"}],
        }
    ).value_aliases == ["r", "r_pairs", "n", "x"]


def test_hostile_names_and_values_stay_quoted_and_bound() -> None:
    query = compile_(
        {
            "aggregations": [
                {
                    "function": "correlation",
                    "column": EVIL,
                    "other_column": "revenue",
                    "alias": "r",
                },
                {
                    "function": "sum",
                    "column": EVIL,
                    "alias": "s",
                    "filters": [{"column": "label", "op": "eq", "value": "'; DROP TABLE x; --"}],
                },
            ]
        }
    )

    assert '"x""; DROP TABLE users; --"' in query.sql
    assert "DROP TABLE x" not in query.sql
    assert "'; DROP TABLE x; --" in query.parameters.values()


# --- validation ----------------------------------------------------------------------------------

SUM_REVENUE = {"function": "sum", "column": "revenue", "alias": "revenue"}


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        pytest.param(
            {
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {"kind": "ratio", "alias": "x", "numerator": "revenue", "denominator": "nope"}
                ],
            },
            [("measures[0].denominator", "unknown_aggregation")],
            id="unknown alias",
        ),
        pytest.param(
            {
                "group_by": [{"column": "category"}],
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {"kind": "difference", "alias": "x", "value": "revenue", "baseline": "category"}
                ],
            },
            [("measures[0].baseline", "unknown_aggregation")],
            id="a group key is not an aggregation",
        ),
        pytest.param(
            {
                "aggregations": [
                    SUM_REVENUE,
                    {"function": "min", "column": "label", "alias": "first"},
                ],
                "measures": [
                    {"kind": "difference", "alias": "x", "value": "revenue", "baseline": "first"}
                ],
            },
            [("measures[0].baseline", "type_mismatch")],
            id="non-numeric input",
        ),
        pytest.param(
            {
                "aggregations": [SUM_REVENUE],
                "measures": [{"kind": "share_of_total", "alias": "x", "of": "revenue"}],
            },
            [("measures[0].kind", "invalid_measure")],
            id="share without groups",
        ),
        pytest.param(
            {
                "group_by": [{"column": "category"}],
                "aggregations": [{"function": "avg", "column": "revenue", "alias": "avg_rev"}],
                "measures": [{"kind": "share_of_total", "alias": "x", "of": "avg_rev"}],
            },
            [("measures[0].of", "invalid_measure")],
            id="share of an average",
        ),
        pytest.param(
            {
                "group_by": [{"column": "category"}],
                "aggregations": [SUM_REVENUE],
                "measures": [{"kind": "share_of_total", "alias": "share", "of": "revenue"}],
                "having": [{"aggregation": "share", "op": "gt", "value": 10}],
            },
            [("having[0].aggregation", "unsupported_measure_filter")],
            id="having on a measure",
        ),
        pytest.param(
            {
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {
                        "kind": "difference",
                        "alias": "revenue",
                        "value": "revenue",
                        "baseline": "revenue_x",
                    }
                ],
            },
            [("measures[0].baseline", "unknown_aggregation")],
            id="inputs are checked before the name",
        ),
        pytest.param(
            {
                "aggregations": [SUM_REVENUE, {"function": "count", "alias": "n"}],
                "measures": [
                    {
                        "kind": "ratio",
                        "alias": "revenue",
                        "numerator": "revenue",
                        "denominator": "n",
                    }
                ],
            },
            [("measures[0].alias", "duplicate_name")],
            id="measure alias clashes with an aggregation",
        ),
        pytest.param(
            {
                "aggregations": [
                    {
                        "function": "correlation",
                        "column": "revenue",
                        "other_column": "units",
                        "alias": "r",
                    },
                    {"function": "count", "alias": "r_pairs"},
                ]
            },
            [("aggregations[1].alias", "duplicate_name")],
            id="an alias clashes with a correlation's pair count",
        ),
        pytest.param(
            {
                "aggregations": [
                    {
                        "function": "correlation",
                        "column": "label",
                        "other_column": "units",
                        "alias": "r",
                    }
                ]
            },
            [("aggregations[0].function", "type_mismatch")],
            id="correlation of a text column",
        ),
        pytest.param(
            {
                "aggregations": [
                    {
                        "function": "correlation",
                        "column": "units",
                        "other_column": "year_date",
                        "alias": "r",
                    }
                ]
            },
            [("aggregations[0].other_column", "type_mismatch")],
            id="correlation with a date column",
        ),
        pytest.param(
            {
                "aggregations": [
                    {
                        "function": "correlation",
                        "column": "units",
                        "other_column": "price",
                        "alias": "r",
                    }
                ]
            },
            [("aggregations[0].other_column", "unknown_column")],
            id="correlation with an unknown column",
        ),
        pytest.param(
            {
                "aggregations": [
                    {**SUM_REVENUE, "filters": [{"column": "yeardate", "op": "is_null"}]}
                ]
            },
            [("aggregations[0].filters[0].column", "unknown_column")],
            id="unknown column in an aggregation filter",
        ),
        pytest.param(
            {
                "aggregations": [
                    {**SUM_REVENUE, "filters": [{"column": "units", "op": "gt", "value": "five"}]}
                ]
            },
            [("aggregations[0].filters[0].value", "invalid_value")],
            id="invalid value in an aggregation filter",
        ),
    ],
)
def test_invalid_measures_are_reported_for_repair(
    plan: dict[str, Any], expected: list[tuple[str, str]]
) -> None:
    assert issues(plan) == expected


def test_a_pair_count_cannot_take_an_existing_name() -> None:
    plan = {
        "aggregations": [
            {"function": "count", "alias": "r_pairs"},
            {"function": "correlation", "column": "revenue", "other_column": "units", "alias": "r"},
        ]
    }

    assert issues(plan) == [("aggregations[1].alias", "duplicate_name")]


def test_measures_and_aggregation_filters_count_toward_the_plan_budget() -> None:
    plan = {
        "aggregations": [REV_2024, REV_2025],
        "measures": [
            {"kind": "difference", "alias": "d", "value": "rev_2025", "baseline": "rev_2024"}
        ],
    }

    assert AnalysisPlan.model_validate(plan).operation_count == 5  # 2 aggs + 2 filters + 1 measure
    tight = CompilerLimits(max_result_rows=100, max_result_columns=50, max_plan_operations=4)
    assert issues(plan, tight) == [("", "plan_too_complex")]


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (
            {"aggregations": [{"function": "correlation", "column": "revenue", "alias": "r"}]},
            "'other_column' is required for, and only for, function 'correlation'",
        ),
        (
            {
                "aggregations": [
                    {"function": "sum", "column": "revenue", "other_column": "units", "alias": "r"}
                ]
            },
            "'other_column' is required for, and only for, function 'correlation'",
        ),
        (
            {
                "aggregations": [
                    {
                        "function": "correlation",
                        "column": "revenue",
                        "other_column": "revenue",
                        "alias": "r",
                    }
                ]
            },
            "a correlation needs two different columns",
        ),
        (
            {
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {
                        "kind": "ratio",
                        "alias": "x",
                        "numerator": "revenue",
                        "denominator": "revenue",
                    }
                ],
            },
            "'numerator' and 'denominator' must be different aggregations",
        ),
        (
            {
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {
                        "kind": "percent_change",
                        "alias": "x",
                        "value": "revenue",
                        "baseline": "revenue",
                    }
                ],
            },
            "'value' and 'baseline' must be different aggregations",
        ),
        (
            {
                "select": ["revenue"],
                "measures": [{"kind": "ratio", "alias": "x", "numerator": "a", "denominator": "b"}],
            },
            "measures require at least one aggregation",
        ),
        (
            {
                "aggregations": [SUM_REVENUE],
                "measures": [
                    {"kind": "share_of_total", "alias": f"m{i}", "of": "revenue"}
                    for i in range(MAX_MEASURES + 1)
                ],
            },
            "List should have at most",
        ),
        (
            {
                "aggregations": [
                    {
                        **SUM_REVENUE,
                        "filters": [{"column": "units", "op": "is_null"}]
                        * (MAX_AGGREGATION_FILTERS + 1),
                    }
                ]
            },
            "List should have at most",
        ),
        (
            {
                "aggregations": [SUM_REVENUE],
                "measures": [{"kind": "growth", "alias": "x", "value": "a", "baseline": "b"}],
            },
            "does not match any of the expected tags",
        ),
    ],
)
def test_structurally_invalid_plans(plan: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        AnalysisPlan.model_validate(plan)


# --- execution on DuckDB -------------------------------------------------------------------------


def _by_name(columns: list[ResultColumn], rows: list[list[Any]]) -> list[dict[str, Any]]:
    return [{c.name: row[i] for i, c in enumerate(columns)} for row in rows]


def test_growth_difference_and_ratio_between_two_periods() -> None:
    columns, rows = run(
        {
            "aggregations": [REV_2024, REV_2025],
            "measures": [
                {
                    "kind": "difference",
                    "alias": "change",
                    "value": "rev_2025",
                    "baseline": "rev_2024",
                },
                {
                    "kind": "percent_change",
                    "alias": "growth",
                    "value": "rev_2025",
                    "baseline": "rev_2024",
                },
                {
                    "kind": "ratio",
                    "alias": "share_2024",
                    "numerator": "rev_2024",
                    "denominator": "rev_2025",
                    "percent": True,
                },
            ],
        }
    )

    [row] = _by_name(columns, rows)
    assert (row["rev_2024"], row["rev_2025"]) == (40.0, 150.0)
    assert row["change"] == 110.0
    assert row["growth"] == pytest.approx(275.0)
    assert row["share_2024"] == pytest.approx(40 / 150 * 100)
    units = {c.name: c.unit for c in columns}
    assert units == {
        "rev_2024": None,
        "rev_2025": None,
        "change": None,
        "growth": "percent",
        "share_2024": "percent",
    }


def test_growth_per_group_and_null_when_the_baseline_is_zero_or_missing() -> None:
    columns, rows = run(
        {
            "group_by": [{"column": "category"}],
            "aggregations": [REV_2024, REV_2025],
            "measures": [
                {
                    "kind": "percent_change",
                    "alias": "growth",
                    "value": "rev_2025",
                    "baseline": "rev_2024",
                }
            ],
        }
    )

    growth = {r["category"]: r["growth"] for r in _by_name(columns, rows)}
    assert growth["A"] == pytest.approx(50.0)
    assert growth["B"] == pytest.approx(0.0)
    assert growth["C"] is None  # no 2024 revenue: no baseline, no growth (never an error)
    assert growth[None] is None


def test_growth_is_relative_to_the_absolute_baseline() -> None:
    table = pa.table({"period": pa.array(["old", "new"]), "profit": pa.array([-10.0, 5.0])})

    columns, rows = run(
        {
            "aggregations": [
                {
                    "function": "sum",
                    "column": "profit",
                    "alias": "before",
                    "filters": [{"column": "period", "op": "eq", "value": "old"}],
                },
                {
                    "function": "sum",
                    "column": "profit",
                    "alias": "after",
                    "filters": [{"column": "period", "op": "eq", "value": "new"}],
                },
            ],
            "measures": [
                {
                    "kind": "percent_change",
                    "alias": "growth",
                    "value": "after",
                    "baseline": "before",
                }
            ],
        },
        table,
    )

    [row] = _by_name(columns, rows)
    assert row["growth"] == pytest.approx(150.0)  # from -10 to +5 is an improvement, not -150%


def test_share_of_total_covers_all_groups_even_with_a_limit() -> None:
    columns, rows = run(
        {
            "group_by": [{"column": "category"}],
            "filters": [{"column": "category", "op": "is_not_null"}],
            "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
            "measures": [{"kind": "share_of_total", "alias": "share", "of": "revenue"}],
            "order_by": [{"field": "share", "direction": "desc"}],
            "limit": 1,
        }
    )

    [top] = _by_name(columns, rows)
    assert top["category"] == "B"
    assert top["share"] == pytest.approx(60 / 90 * 100)  # of A+B+C, computed before the limit


def test_shares_of_counts_add_up_to_100() -> None:
    columns, rows = run(
        {
            "group_by": [{"column": "category"}],
            "aggregations": [{"function": "count", "alias": "n"}],
            "measures": [{"kind": "share_of_total", "alias": "share", "of": "n"}],
        }
    )

    shares = [r["share"] for r in _by_name(columns, rows)]
    assert math.fsum(shares) == pytest.approx(100.0)


def test_an_empty_conditional_aggregate_is_null_and_so_is_its_measure() -> None:
    columns, rows = run(
        {
            "aggregations": [
                REV_2025,
                {
                    "function": "sum",
                    "column": "revenue",
                    "alias": "rev_1999",
                    "filters": [{"column": "year_date", "op": "lt", "value": "2000-01-01"}],
                },
            ],
            "measures": [
                {
                    "kind": "percent_change",
                    "alias": "growth",
                    "value": "rev_2025",
                    "baseline": "rev_1999",
                }
            ],
        }
    )

    [row] = _by_name(columns, rows)
    assert (row["rev_1999"], row["growth"]) == (None, None)


def test_correlation_uses_complete_pairs_and_matches_python() -> None:
    columns, rows = run(
        {
            "aggregations": [
                {
                    "function": "correlation",
                    "column": "revenue",
                    "other_column": "units",
                    "alias": "r",
                }
            ]
        }
    )

    [row] = _by_name(columns, rows)
    pairs = [
        (r, u)
        for r, u in zip(TABLE["revenue"].to_pylist(), TABLE["units"].to_pylist(), strict=True)
        if r is not None and u is not None
    ]
    assert row["r_pairs"] == len(pairs) == 5  # the row with a missing value is left out
    assert row["r"] == pytest.approx(statistics.correlation(*zip(*pairs, strict=True)))
    assert {c.name: c.type.value for c in columns} == {"r": "float", "r_pairs": "integer"}


@pytest.mark.parametrize(
    "plan_filters",
    [
        pytest.param([], id="constant column"),
        pytest.param([{"column": "category", "op": "eq", "value": "C"}], id="a single pair"),
    ],
)
def test_an_undefined_correlation_is_null(plan_filters: list[dict[str, Any]]) -> None:
    other = "flat" if not plan_filters else "units"
    columns, rows = run(
        {
            "filters": plan_filters,
            "aggregations": [
                {
                    "function": "correlation",
                    "column": "revenue",
                    "other_column": other,
                    "alias": "r",
                }
            ],
        }
    )

    [row] = _by_name(columns, rows)
    assert row["r"] is None  # DuckDB's NaN becomes JSON null


def test_correlation_per_group() -> None:
    columns, rows = run(
        {
            "group_by": [{"column": "category"}],
            "filters": [{"column": "category", "op": "in", "values": ["A", "B"]}],
            "aggregations": [
                {
                    "function": "correlation",
                    "column": "revenue",
                    "other_column": "units",
                    "alias": "r",
                }
            ],
        }
    )

    by_category = {r["category"]: (r["r"], r["r_pairs"]) for r in _by_name(columns, rows)}
    assert by_category["A"] == (pytest.approx(1.0), 2)
    assert by_category["B"] == (None, 2)  # revenue does not vary within B


# --- properties: random tables against plain Python ----------------------------------------------

values = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)


@settings(max_examples=60, deadline=None)
@given(
    rows=st.lists(
        st.tuples(st.sampled_from(["x", "y", "z"]), st.sampled_from([2024, 2025]), values),
        min_size=1,
        max_size=40,
    )
)
def test_growth_and_ratio_match_python(rows: list[tuple[str, int, float]]) -> None:
    table = pa.table(
        {
            "g": pa.array([r[0] for r in rows]),
            "year": pa.array([r[1] for r in rows], pa.int64()),
            "v": pa.array([r[2] for r in rows], pa.float64()),
        }
    )
    columns, result = run(
        {
            "group_by": [{"column": "g"}],
            "aggregations": [
                {
                    "function": "sum",
                    "column": "v",
                    "alias": "a",
                    "filters": [{"column": "year", "op": "eq", "value": 2025}],
                },
                {
                    "function": "sum",
                    "column": "v",
                    "alias": "b",
                    "filters": [{"column": "year", "op": "eq", "value": 2024}],
                },
            ],
            "measures": [
                {"kind": "percent_change", "alias": "growth", "value": "a", "baseline": "b"},
                {"kind": "ratio", "alias": "ratio", "numerator": "a", "denominator": "b"},
                {"kind": "difference", "alias": "diff", "value": "a", "baseline": "b"},
            ],
        },
        table,
    )

    for row in _by_name(columns, result):
        group = [r for r in rows if r[0] == row["g"]]
        a = [r[2] for r in group if r[1] == 2025]
        b = [r[2] for r in group if r[1] == 2024]
        sum_a, sum_b = (math.fsum(a) if a else None), (math.fsum(b) if b else None)
        if sum_a is None or sum_b is None:
            assert row["diff"] is None
            continue
        assert row["diff"] == pytest.approx(sum_a - sum_b, rel=1e-9, abs=1e-6)
        if sum_b == 0:
            assert (row["growth"], row["ratio"]) == (None, None)
            continue
        # A tiny (subnormal) baseline can overflow to infinity: results are JSON, so the
        # engine reports a non-finite value as null, like every other result value.
        expected_growth = _finite((sum_a - sum_b) / abs(sum_b) * 100)
        expected_ratio = _finite(sum_a / sum_b)
        assert row["growth"] == (
            None if expected_growth is None else pytest.approx(expected_growth, rel=1e-6, abs=1e-6)
        )
        assert row["ratio"] == (
            None if expected_ratio is None else pytest.approx(expected_ratio, rel=1e-6, abs=1e-9)
        )


def _finite(value: float) -> float | None:
    return value if math.isfinite(value) else None


@settings(max_examples=60, deadline=None)
@given(
    pairs=st.lists(
        st.tuples(st.integers(-1000, 1000), st.integers(-1000, 1000) | st.none()),
        min_size=0,
        max_size=40,
    )
)
def test_correlation_matches_python(pairs: list[tuple[int, int | None]]) -> None:
    table = pa.table(
        {
            "x": pa.array([p[0] for p in pairs], pa.float64()),
            "y": pa.array([p[1] for p in pairs], pa.float64()),
        }
    )
    columns, result = run(
        {
            "aggregations": [
                {"function": "correlation", "column": "y", "other_column": "x", "alias": "r"}
            ]
        },
        table,
    )

    [row] = _by_name(columns, result)
    complete = [(float(x), float(y)) for x, y in pairs if y is not None]
    assert row["r_pairs"] == len(complete)
    try:
        expected = (
            statistics.correlation(*zip(*complete, strict=True)) if len(complete) > 1 else None
        )
    except statistics.StatisticsError:  # a constant column
        expected = None
    if expected is None:
        assert row["r"] is None
    else:
        assert row["r"] == pytest.approx(expected, abs=1e-9)
