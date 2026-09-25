"""Compiler tests: generated SQL and parameters are checked exactly, without executing.

The central property: nothing from a plan reaches SQL text except schema column names
(quoted) and validated aliases (quoted); every value is a bound parameter.
"""

import datetime as dt
from typing import Any

import pytest
from pydantic import ValidationError

from app.services.analysis.compiler import (
    CompiledQuery,
    CompilerLimits,
    compile_plan,
    quote_identifier,
)
from app.services.analysis.errors import InvalidPlanError
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.types import DatasetSchema, LogicalType, logical_type_from_arrow

LIMITS = CompilerLimits(max_result_rows=1000, max_result_columns=50, max_plan_operations=50)
EVIL = 'x"; DROP TABLE users; --'

SCHEMA = DatasetSchema.from_column_schema(
    [
        {"name": "order_id", "dtype": "int64"},
        {"name": "order_date", "dtype": "date32[day]"},
        {"name": "created_at", "dtype": "timestamp[s]"},
        {"name": "region", "dtype": "string"},
        {"name": "quantity", "dtype": "int64"},
        {"name": "unit_price", "dtype": "double"},
        {"name": "revenue", "dtype": "double"},
        {"name": "returned", "dtype": "bool"},
        {"name": "duration", "dtype": "duration[s]"},
        {"name": EVIL, "dtype": "string"},
    ]
)


def compile_(plan: dict[str, Any], limits: CompilerLimits = LIMITS) -> CompiledQuery:
    return compile_plan(AnalysisPlan.model_validate(plan), SCHEMA, limits)


def issues(plan: dict[str, Any], limits: CompilerLimits = LIMITS) -> list[tuple[str, str]]:
    with pytest.raises(InvalidPlanError) as exc_info:
        compile_(plan, limits)
    return [(issue.path, issue.code) for issue in exc_info.value.issues]


# --- types --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dtype", "expected"),
    [
        ("int64", LogicalType.INTEGER),
        ("uint8", LogicalType.INTEGER),
        ("double", LogicalType.FLOAT),
        ("decimal128(38, 0)", LogicalType.INTEGER),
        ("decimal128(10, 2)", LogicalType.FLOAT),
        ("bool", LogicalType.BOOLEAN),
        ("string", LogicalType.STRING),
        ("date32[day]", LogicalType.DATE),
        ("timestamp[us, tz=UTC]", LogicalType.TIMESTAMP),
        ("duration[s]", LogicalType.OTHER),
        ("binary", LogicalType.OTHER),
    ],
)
def test_logical_types(dtype: str, expected: LogicalType) -> None:
    assert logical_type_from_arrow(dtype) is expected


def test_identifier_quoting_doubles_quotes() -> None:
    assert quote_identifier("revenue") == '"revenue"'
    assert quote_identifier(EVIL) == '"x""; DROP TABLE users; --"'
    with pytest.raises(ValueError, match="NUL"):
        quote_identifier("a\x00b")


# --- valid plans: exact SQL + parameters --------------------------------------------------


def test_simple_select_with_limit() -> None:
    query = compile_({"select": ["region", "revenue"], "limit": 10})

    assert query.sql == 'SELECT "region", "revenue" FROM "dataset"\nLIMIT $p1'
    assert query.parameters == {"p1": 11}  # limit + 1 reveals truncation
    assert query.source_columns == ("region", "revenue")
    assert query.output_columns == ("region", "revenue")
    assert (query.mode, query.row_limit, query.explicit_limit) == ("rows", 10, True)


def test_select_omitted_means_all_columns_and_default_row_cap() -> None:
    query = compile_({})

    assert query.output_columns == tuple(SCHEMA.names)
    assert query.source_columns == tuple(SCHEMA.names)
    assert (query.row_limit, query.explicit_limit) == (1000, False)
    assert query.parameters == {"p1": 1001}


def test_filters_are_parameterised() -> None:
    query = compile_(
        {
            "select": ["order_id"],
            "filters": [
                {"column": "region", "op": "eq", "value": "North"},
                {"column": "revenue", "op": "gte", "value": 100},
                {"column": "quantity", "op": "in", "values": [1, 2, 3]},
                {
                    "column": "order_date",
                    "op": "between",
                    "low": "2024-01-01",
                    "high": "2024-03-31",
                },
                {"column": "created_at", "op": "lt", "value": "2024-06-01T12:00:00"},
                {"column": "returned", "op": "ne", "value": True},
                {"column": "unit_price", "op": "is_not_null"},
                {"column": "region", "op": "contains", "value": "OR", "case_sensitive": False},
            ],
            "limit": 5,
        }
    )

    assert query.sql == (
        'SELECT "order_id" FROM "dataset"\n'
        'WHERE "region" = $p1 AND "revenue" >= $p2 AND "quantity" IN ($p3, $p4, $p5) '
        'AND "order_date" BETWEEN $p6 AND $p7 AND "created_at" < $p8 AND "returned" <> $p9 '
        'AND "unit_price" IS NOT NULL AND contains(lower("region"), $p10)\n'
        "LIMIT $p11"
    )
    assert query.parameters == {
        "p1": "North",
        "p2": 100,
        "p3": 1,
        "p4": 2,
        "p5": 3,
        "p6": dt.date(2024, 1, 1),
        "p7": dt.date(2024, 3, 31),
        "p8": dt.datetime(2024, 6, 1, 12, 0),
        "p9": True,
        "p10": "or",  # lowered for case-insensitive matching
        "p11": 6,
    }
    assert query.source_columns == (
        "order_id", "order_date", "created_at", "region",
        "quantity", "unit_price", "revenue", "returned",
    )  # fmt: skip


def test_row_ordering_with_null_placement() -> None:
    query = compile_(
        {
            "select": ["region", "revenue"],
            "order_by": [
                {"field": "revenue", "direction": "desc"},
                {"field": "region", "nulls": "first"},
            ],
            "limit": 3,
        }
    )

    assert 'ORDER BY "revenue" DESC NULLS LAST, "region" ASC NULLS FIRST' in query.sql


def test_grouped_aggregation_by_month() -> None:
    query = compile_(
        {
            "group_by": [{"column": "order_date", "granularity": "month"}],
            "aggregations": [
                {"function": "sum", "column": "revenue", "alias": "total"},
                {"function": "count", "alias": "orders"},
            ],
        }
    )

    bucket = "CAST(date_trunc('month', \"order_date\") AS DATE)"
    assert query.sql == (
        f'SELECT {bucket} AS "order_date_month", sum("revenue") AS "total", '
        f'count(*) AS "orders" FROM "dataset"\n'
        f"GROUP BY {bucket}\n"
        'ORDER BY "order_date_month" ASC NULLS LAST\n'
        "LIMIT $p1"
    )
    assert query.output_columns == ("order_date_month", "total", "orders")
    assert query.mode == "aggregate"


@pytest.mark.parametrize(
    ("aggregation", "expected_sql"),
    [
        ({"function": "count", "column": "region"}, 'count("region")'),
        ({"function": "count_distinct", "column": "region"}, 'count(DISTINCT "region")'),
        ({"function": "sum", "column": "quantity"}, 'sum("quantity")'),
        ({"function": "avg", "column": "revenue"}, 'avg("revenue")'),
        ({"function": "min", "column": "order_date"}, 'min("order_date")'),
        ({"function": "max", "column": "region"}, 'max("region")'),
        ({"function": "stddev", "column": "revenue"}, 'stddev_samp("revenue")'),
        ({"function": "median", "column": "revenue"}, 'quantile_cont("revenue", 0.5)'),
        (
            {"function": "percentile", "column": "revenue", "percentile": 0.9},
            'quantile_cont("revenue", $p1)',
        ),
    ],
)
def test_every_aggregate_function(aggregation: dict[str, Any], expected_sql: str) -> None:
    query = compile_({"aggregations": [{**aggregation, "alias": "value"}]})

    assert query.sql.startswith(f'SELECT {expected_sql} AS "value" FROM "dataset"')
    assert "GROUP BY" not in query.sql  # a single overall row
    if aggregation["function"] == "percentile":
        assert query.parameters["p1"] == 0.9


def test_week_quarter_year_buckets_on_timestamps() -> None:
    for granularity in ("day", "week", "quarter", "year"):
        query = compile_(
            {
                "group_by": [
                    {"column": "created_at", "granularity": granularity, "alias": "period"}
                ],
                "aggregations": [{"function": "count", "alias": "n"}],
            }
        )
        assert f'date_trunc(\'{granularity}\', "created_at") AS "period"' in query.sql
        assert "CAST(" not in query.sql  # timestamps stay timestamps


def test_having_and_order_by_aggregate_alias() -> None:
    query = compile_(
        {
            "group_by": [{"column": "region"}],
            "aggregations": [{"function": "sum", "column": "revenue", "alias": "total"}],
            "having": [{"aggregation": "total", "op": "gt", "value": 1000}],
            "order_by": [{"field": "total", "direction": "desc"}],
            "limit": 3,
        }
    )

    assert 'HAVING sum("revenue") > $p1' in query.sql
    assert 'ORDER BY "total" DESC NULLS LAST' in query.sql
    assert query.parameters == {"p1": 1000, "p2": 4}


def test_derived_columns_use_a_cte_and_safe_division() -> None:
    query = compile_(
        {
            "derived": [
                {
                    "name": "unit_revenue",
                    "expression": {
                        "kind": "binary",
                        "op": "divide",
                        "left": {"kind": "column", "column": "revenue"},
                        "right": {"kind": "column", "column": "quantity"},
                    },
                },
                {
                    "name": "net",
                    "expression": {
                        "kind": "binary",
                        "op": "multiply",
                        "left": {"kind": "column", "column": "revenue"},
                        "right": {"kind": "number", "value": 0.8},
                    },
                },
            ],
            "select": ["order_id", "unit_revenue", "net"],
            "filters": [{"column": "unit_revenue", "op": "gt", "value": 10}],
            "limit": 10,
        }
    )

    assert query.sql == (
        'WITH "base" AS (SELECT *, ("revenue" / NULLIF("quantity", 0)) AS "unit_revenue", '
        '("revenue" * $p1) AS "net" FROM "dataset")\n'
        'SELECT "order_id", "unit_revenue", "net" FROM "base"\n'
        'WHERE "unit_revenue" > $p2\n'
        "LIMIT $p3"
    )
    assert query.parameters == {"p1": 0.8, "p2": 10, "p3": 11}
    assert query.source_columns == ("order_id", "quantity", "revenue")


def test_count_star_still_loads_one_column() -> None:
    query = compile_({"aggregations": [{"function": "count", "alias": "rows"}]})

    assert query.source_columns == ("order_id",)


def test_malicious_column_name_is_just_a_quoted_identifier() -> None:
    query = compile_({"select": [EVIL], "filters": [{"column": EVIL, "op": "eq", "value": "a"}]})

    assert query.sql == (
        'SELECT "x""; DROP TABLE users; --" FROM "dataset"\n'
        'WHERE "x""; DROP TABLE users; --" = $p1\n'
        "LIMIT $p2"
    )


def test_malicious_values_only_ever_appear_as_parameters() -> None:
    payload = "'; DROP TABLE users; -- \" $p1 ?"
    query = compile_(
        {
            "select": ["region"],
            "filters": [
                {"column": "region", "op": "eq", "value": payload},
                {"column": "region", "op": "in", "values": [payload, "a'b"]},
                {"column": "region", "op": "starts_with", "value": "%_*"},
            ],
            "limit": 1,
        }
    )

    assert payload not in query.sql
    assert "DROP" not in query.sql
    assert "'" not in query.sql  # the compiler emits no string literals for values
    assert list(query.parameters.values())[:4] == [payload, payload, "a'b", "%_*"]


# --- invalid plans: structural (Pydantic) ---------------------------------------------------


@pytest.mark.parametrize(
    "plan",
    [
        {"sql": "SELECT * FROM users"},  # no SQL field exists
        {"select": ["region"], "raw": "1=1"},
        {"filters": [{"column": "region", "op": "like", "value": "%"}]},  # operator not allowlisted
        {"filters": [{"column": "region", "op": "eq; DROP", "value": "a"}]},
        {"filters": [{"column": "region", "op": "eq", "value": None}]},  # use is_null
        {"filters": [{"column": "region", "op": "eq", "value": ["a"]}]},
        {"filters": [{"column": "region", "op": "in", "values": []}]},
        {"aggregations": [{"function": "exec", "column": "region", "alias": "a"}]},
        {"aggregations": [{"function": "read_csv", "column": "region", "alias": "a"}]},
        {"aggregations": [{"function": "sum", "alias": "a"}]},  # column required
        {"aggregations": [{"function": "percentile", "column": "revenue", "alias": "a"}]},
        {"aggregations": [{"function": "count", "alias": 'a"; --'}]},  # alias pattern
        {"aggregations": [{"function": "count", "alias": "a"}], "select": ["region"]},
        {"group_by": [{"column": "region"}]},  # group_by needs an aggregation
        {"order_by": [{"field": "revenue", "direction": "sideways"}]},
        {"order_by": [{"field": "revenue", "direction": "DESC"}]},  # enums are exact
        {"limit": 0},
        {"limit": "10"},  # strict: no string-to-int coercion
        {
            "group_by": [{"column": "order_date", "granularity": "decade"}],
            "aggregations": [{"function": "count", "alias": "n"}],
        },
        {"derived": [{"name": "x", "expression": {"kind": "sql", "text": "1"}}]},
        {"derived": [{"name": "x", "expression": {"kind": "number", "value": float("inf")}}]},
    ],
)
def test_structurally_invalid_plans_are_rejected(plan: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate(plan)


def test_overly_nested_expression_is_rejected() -> None:
    expression: dict[str, Any] = {"kind": "column", "column": "revenue"}
    for _ in range(5):
        expression = {"kind": "binary", "op": "add", "left": expression, "right": expression}

    with pytest.raises(ValidationError, match="too complex"):
        AnalysisPlan.model_validate({"derived": [{"name": "deep", "expression": expression}]})


def test_list_sizes_are_bounded() -> None:
    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate({"filters": [{"column": "region", "op": "is_null"}] * 21})
    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate(
            {"filters": [{"column": "region", "op": "in", "values": list(range(101))}]}
        )


# --- invalid plans: schema-aware (compiler) --------------------------------------------------


def test_unknown_column_suggests_close_matches() -> None:
    with pytest.raises(InvalidPlanError) as exc_info:
        compile_({"select": ["revenu"]})

    [issue] = exc_info.value.issues
    assert (issue.path, issue.code) == ("select[0]", "unknown_column")
    assert "'revenue'" in issue.message


def test_column_names_are_exact_not_case_folded() -> None:
    assert issues({"select": ["REVENUE"]}) == [("select[0]", "unknown_column")]


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            {"aggregations": [{"function": "sum", "column": "region", "alias": "a"}]},
            ("aggregations[0].function", "type_mismatch"),
        ),
        (
            {"aggregations": [{"function": "avg", "column": "returned", "alias": "a"}]},
            ("aggregations[0].function", "type_mismatch"),
        ),
        (
            {"aggregations": [{"function": "avg", "column": "order_date", "alias": "a"}]},
            ("aggregations[0].function", "type_mismatch"),
        ),
        (
            {"aggregations": [{"function": "max", "column": "duration", "alias": "a"}]},
            ("aggregations[0].function", "type_mismatch"),
        ),
        (
            {
                "group_by": [{"column": "region", "granularity": "month"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
            ("group_by[0].granularity", "type_mismatch"),
        ),
        (
            {"filters": [{"column": "revenue", "op": "contains", "value": "1"}]},
            ("filters[0].op", "type_mismatch"),
        ),
        (
            {"filters": [{"column": "returned", "op": "gt", "value": True}]},
            ("filters[0].op", "type_mismatch"),
        ),
        (
            {"filters": [{"column": "duration", "op": "eq", "value": 1}]},
            ("filters[0].op", "type_mismatch"),
        ),
        (
            {"filters": [{"column": "revenue", "op": "eq", "value": "100"}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "revenue", "op": "eq", "value": True}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "region", "op": "eq", "value": 5}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "returned", "op": "eq", "value": "true"}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "order_date", "op": "gt", "value": "01/02/2024"}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "order_date", "op": "gt", "value": "2024-01-01T10:00:00"}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "created_at", "op": "gt", "value": "yesterday"}]},
            ("filters[0].value", "invalid_value"),
        ),
        (
            {"filters": [{"column": "revenue", "op": "between", "low": 10, "high": 5}]},
            ("filters[0].low", "empty_range"),
        ),
        (
            {"derived": [{"name": "x", "expression": {"kind": "column", "column": "region"}}]},
            ("derived[0].expression.column", "type_mismatch"),
        ),
        (
            {"derived": [{"name": "Revenue", "expression": {"kind": "number", "value": 1}}]},
            ("derived[0].name", "duplicate_name"),
        ),
        ({"order_by": [{"field": "duration"}], "limit": 1}, ("order_by[0].field", "type_mismatch")),
        ({"limit": 1001}, ("limit", "limit_too_large")),
    ],
)
def test_schema_aware_rejections(plan: dict[str, Any], expected: tuple[str, str]) -> None:
    assert issues(plan) == [expected]


def test_aggregate_order_by_must_name_an_output() -> None:
    plan = {
        "group_by": [{"column": "region"}],
        "aggregations": [{"function": "count", "alias": "n"}],
        "order_by": [{"field": "revenue"}],
    }

    assert issues(plan) == [("order_by[0].field", "unknown_output")]


def test_having_must_reference_an_aggregation_alias() -> None:
    plan = {
        "group_by": [{"column": "region"}],
        "aggregations": [{"function": "count", "alias": "n"}],
        "having": [{"aggregation": "total", "op": "gt", "value": 1}],
    }

    assert issues(plan) == [("having[0].aggregation", "unknown_aggregation")]


def test_duplicate_output_names_are_rejected_case_insensitively() -> None:
    plan = {
        "group_by": [{"column": "region"}],
        "aggregations": [{"function": "count", "alias": "REGION"}],
    }

    assert issues(plan) == [("aggregations[0].alias", "duplicate_name")]


def test_all_problems_are_reported_at_once() -> None:
    plan = {
        "select": ["nope", "region"],
        "filters": [
            {"column": "revenue", "op": "eq", "value": "x"},
            {"column": "missing", "op": "is_null"},
        ],
        "limit": 5000,
    }

    # Every problem is reported in one pass (their order is not part of the contract).
    assert sorted(issues(plan)) == [
        ("filters[0].value", "invalid_value"),
        ("filters[1].column", "unknown_column"),
        ("limit", "limit_too_large"),
        ("select[0]", "unknown_column"),
    ]


def test_result_column_limit() -> None:
    small = CompilerLimits(max_result_rows=1000, max_result_columns=3, max_plan_operations=50)

    assert issues({}, small) == [("select", "too_many_columns")]


def test_plan_operation_limit() -> None:
    tight = CompilerLimits(max_result_rows=1000, max_result_columns=50, max_plan_operations=3)
    plan = {"filters": [{"column": "region", "op": "is_null"}] * 4, "limit": 1}

    assert issues(plan, tight) == [("", "plan_too_complex")]


def test_error_messages_never_contain_filter_values() -> None:
    secret = "customer-secret-value-123"
    with pytest.raises(InvalidPlanError) as exc_info:
        compile_({"filters": [{"column": "revenue", "op": "eq", "value": secret}]})

    assert secret not in str(exc_info.value.details)


# --- remaining rejection paths ------------------------------------------------------------------

TIMESTAMP_BETWEEN_MIXED = {
    "filters": [
        {
            "column": "created_at",
            "op": "between",
            "low": "2024-01-01T00:00:00+02:00",
            "high": "2024-02-01T00:00:00",
        }
    ]
}


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            {
                "derived": [
                    {
                        "name": "x",
                        "expression": {
                            "kind": "binary",
                            "op": "add",
                            "left": {"kind": "column", "column": "nope"},
                            "right": {"kind": "number", "value": 1},
                        },
                    }
                ]
            },
            [("derived[0].expression.left.column", "unknown_column")],
        ),
        (
            {"filters": [{"column": "duration", "op": "in", "values": [1]}]},
            [("filters[0].op", "type_mismatch")],
        ),
        (
            {"filters": [{"column": "quantity", "op": "in", "values": [1, "two", 3]}]},
            [("filters[0].values[1]", "invalid_value")],
        ),
        (
            {"filters": [{"column": "returned", "op": "between", "low": False, "high": True}]},
            [("filters[0].op", "type_mismatch")],
        ),
        (
            {"filters": [{"column": "revenue", "op": "between", "low": "a", "high": 5}]},
            [("filters[0].low", "invalid_value")],
        ),
        (TIMESTAMP_BETWEEN_MIXED, [("filters[0].low", "invalid_value")]),
        ({"select": ["region", "region"]}, [("select[1]", "duplicate_name")]),
        (
            {"select": ["region"], "order_by": [{"field": "nope"}], "limit": 1},
            [("order_by[0].field", "unknown_column")],
        ),
        (
            {
                "group_by": [{"column": "duration"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
            [("group_by[0].column", "type_mismatch")],
        ),
        (
            {
                "group_by": [{"column": "nope"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
            [("group_by[0].column", "unknown_column")],
        ),
        (
            {"aggregations": [{"function": "sum", "column": "nope", "alias": "a"}]},
            [("aggregations[0].column", "unknown_column")],
        ),
        (
            {
                "aggregations": [{"function": "max", "column": "region", "alias": "m"}],
                "having": [{"aggregation": "m", "op": "gt", "value": 5}],
            },
            [("having[0].value", "invalid_value")],
        ),
        (
            {
                "aggregations": [
                    {"function": "count_distinct", "column": "returned", "alias": "n"}
                ],
                "having": [{"aggregation": "n", "op": "eq", "value": True}],
            },
            [("having[0].value", "invalid_value")],
        ),
    ],
)
def test_more_rejections(plan: dict[str, Any], expected: list[tuple[str, str]]) -> None:
    assert issues(plan) == expected


def test_having_on_a_date_aggregate_binds_a_date() -> None:
    query = compile_(
        {
            "group_by": [{"column": "region"}],
            "aggregations": [{"function": "max", "column": "order_date", "alias": "last"}],
            "having": [{"aggregation": "last", "op": "gte", "value": "2025-01-01"}],
        }
    )

    assert 'HAVING max("order_date") >= $p1' in query.sql
    assert query.parameters["p1"] == dt.date(2025, 1, 1)
