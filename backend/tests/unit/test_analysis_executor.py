"""Execution against real DuckDB (in-process): semantics, limits and the sandbox."""

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services.analysis.compiler import CompiledQuery, CompilerLimits, compile_plan
from app.services.analysis.errors import (
    DatasetDataUnavailableError,
    QueryExecutionError,
    QueryResourceLimitError,
    QueryTimeoutError,
    ResultTooLargeError,
)
from app.services.analysis.executor import ExecutionLimits, execute, load_table
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import result_columns, result_rows, to_json_scalar
from app.services.analysis.types import DatasetSchema

EXEC = ExecutionLimits(timeout_seconds=10, memory_limit_mb=256, threads=2)
COMPILE = CompilerLimits(max_result_rows=100, max_result_columns=50, max_plan_operations=50)

TABLE = pa.table(
    {
        "id": pa.array([1, 2, 3, 4, 5, 6], pa.int64()),
        "region": pa.array(["North", "South", "North", None, "East", "North"]),
        "amount": pa.array([10.0, 20.0, None, 40.0, 50.0, 30.0]),
        "qty": pa.array([1, 0, 2, 4, 5, 3], pa.int64()),
        "day": pa.array(
            [
                dt.date(2024, 1, 5),
                dt.date(2024, 1, 20),
                dt.date(2024, 2, 1),
                dt.date(2024, 4, 15),
                None,
                dt.date(2025, 1, 1),
            ]
        ),
        "active": pa.array([True, False, True, None, True, False]),
    }
)
SCHEMA = DatasetSchema.from_column_schema(
    [{"name": f.name, "dtype": str(f.type)} for f in TABLE.schema]
)


def run(
    plan: dict[str, Any], table: Any = TABLE, compile_limits: CompilerLimits = COMPILE
) -> tuple[list[str], list[list[Any]], bool]:
    schema = DatasetSchema.from_column_schema(
        [{"name": f.name, "dtype": str(f.type)} for f in table.schema]
    )
    query = compile_plan(AnalysisPlan.model_validate(plan), schema, compile_limits)
    raw = execute(query, table.select(list(query.source_columns)), EXEC)
    return [c.name for c in result_columns(raw.table.schema)], result_rows(raw.table), raw.truncated


def raw_query(sql: str, *, limit: int = 10) -> CompiledQuery:
    """Test-only: hand-built SQL to probe the sandbox (the compiler never emits these)."""
    return CompiledQuery(
        sql=sql,
        parameters={},
        source_columns=("id",),
        output_columns=(),
        mode="rows",
        row_limit=limit,
        explicit_limit=True,
    )


# --- semantics with exact values --------------------------------------------------------------


def test_filter_sort_and_projection() -> None:
    columns, rows, truncated = run(
        {
            "select": ["id", "amount"],
            "filters": [{"column": "region", "op": "eq", "value": "North"}],
            "order_by": [{"field": "amount", "direction": "desc"}],
            "limit": 10,
        }
    )

    assert columns == ["id", "amount"]
    assert rows == [[6, 30.0], [1, 10.0], [3, None]]  # NULL sorts last by default
    assert truncated is False


def test_null_semantics_of_aggregates() -> None:
    _, rows, _ = run(
        {
            "aggregations": [
                {"function": "count", "alias": "all_rows"},
                {"function": "count", "column": "amount", "alias": "non_null"},
                {"function": "count_distinct", "column": "region", "alias": "regions"},
                {"function": "sum", "column": "amount", "alias": "total"},
                {"function": "avg", "column": "amount", "alias": "mean"},
                {"function": "min", "column": "day", "alias": "first_day"},
                {"function": "max", "column": "region", "alias": "last_region"},
            ]
        }
    )

    # count(*) counts rows; count(col)/count_distinct skip NULLs; avg ignores NULLs.
    assert rows == [[6, 5, 3, 150.0, 30.0, "2024-01-05", "South"]]


def test_statistics_match_reference_values() -> None:
    import statistics

    values = [10.0, 20.0, 40.0, 50.0, 30.0]  # non-null amounts
    _, rows, _ = run(
        {
            "aggregations": [
                {"function": "stddev", "column": "amount", "alias": "sd"},
                {"function": "median", "column": "amount", "alias": "med"},
                {"function": "percentile", "column": "amount", "percentile": 0.9, "alias": "p90"},
            ]
        }
    )

    sd, med, p90 = rows[0]
    assert sd == pytest.approx(statistics.stdev(values))
    assert med == pytest.approx(statistics.median(values))
    ordered = sorted(values)
    position = 0.9 * (len(ordered) - 1)  # linear interpolation (quantile_cont)
    lower = int(position)
    expected = ordered[lower] + (ordered[lower + 1] - ordered[lower]) * (position - lower)
    assert p90 == pytest.approx(expected)


def test_group_by_puts_nulls_in_their_own_group() -> None:
    _, rows, _ = run(
        {
            "group_by": [{"column": "region"}],
            "aggregations": [{"function": "count", "alias": "n"}],
        }
    )

    assert rows == [["East", 1], ["North", 3], ["South", 1], [None, 1]]


def test_comparisons_exclude_nulls_and_is_null_finds_them() -> None:
    _, ne_rows, _ = run(
        {
            "select": ["id"],
            "filters": [{"column": "region", "op": "ne", "value": "North"}],
            "order_by": [{"field": "id"}],
            "limit": 10,
        }
    )
    _, null_rows, _ = run(
        {"select": ["id"], "filters": [{"column": "region", "op": "is_null"}], "limit": 10}
    )

    assert ne_rows == [[2], [5]]  # id 4 (NULL region) is not "not North": SQL 3-valued logic
    assert null_rows == [[4]]


def test_date_buckets() -> None:
    _, rows, _ = run(
        {
            "group_by": [{"column": "day", "granularity": "quarter", "alias": "quarter"}],
            "aggregations": [{"function": "sum", "column": "qty", "alias": "units"}],
        }
    )

    assert rows == [["2024-01-01", 3], ["2024-04-01", 4], ["2025-01-01", 3], [None, 5]]


def test_week_buckets_start_on_monday() -> None:
    _, rows, _ = run(
        {
            "filters": [{"column": "day", "op": "lt", "value": "2024-02-01"}],
            "group_by": [{"column": "day", "granularity": "week", "alias": "week"}],
            "aggregations": [{"function": "count", "alias": "n"}],
        }
    )

    assert rows == [["2024-01-01", 1], ["2024-01-15", 1]]  # both Mondays


def test_division_by_zero_is_null() -> None:
    _, rows, _ = run(
        {
            "derived": [
                {
                    "name": "per_unit",
                    "expression": {
                        "kind": "binary",
                        "op": "divide",
                        "left": {"kind": "column", "column": "amount"},
                        "right": {"kind": "column", "column": "qty"},
                    },
                }
            ],
            "select": ["id", "per_unit"],
            "order_by": [{"field": "id"}],
            "limit": 3,
        }
    )

    assert rows == [[1, 10.0], [2, None], [3, None]]  # 20/0 -> NULL; NULL/2 -> NULL


def test_text_filters_treat_wildcards_literally() -> None:
    table = pa.table({"name": ["50% off", "5000 off", "a_b", "axb", "Alpha"]})

    _, percent, _ = run(
        {"filters": [{"column": "name", "op": "contains", "value": "%"}], "limit": 10}, table
    )
    _, underscore, _ = run(
        {"filters": [{"column": "name", "op": "contains", "value": "_"}], "limit": 10}, table
    )
    _, insensitive, _ = run(
        {
            "filters": [
                {"column": "name", "op": "starts_with", "value": "al", "case_sensitive": False}
            ],
            "limit": 10,
        },
        table,
    )

    assert percent == [["50% off"]]
    assert underscore == [["a_b"]]
    assert insensitive == [["Alpha"]]


def test_empty_results() -> None:
    _, rows, _ = run(
        {
            "select": ["id"],
            "filters": [{"column": "region", "op": "eq", "value": "Mars"}],
            "limit": 5,
        }
    )
    _, totals, _ = run(
        {
            "filters": [{"column": "region", "op": "eq", "value": "Mars"}],
            "aggregations": [
                {"function": "count", "alias": "n"},
                {"function": "sum", "column": "amount", "alias": "total"},
            ],
        }
    )

    assert rows == []
    assert totals == [[0, None]]  # SUM over no rows is NULL, COUNT is 0


# --- result limits ------------------------------------------------------------------------------


def test_unbounded_result_over_the_cap_is_an_error_not_a_silent_cut() -> None:
    big = pa.table({"n": pa.array(range(150), pa.int64())})

    with pytest.raises(ResultTooLargeError, match="more than 100 rows"):
        run({"select": ["n"]}, big)


def test_explicit_limit_truncates_and_says_so() -> None:
    big = pa.table({"n": pa.array(range(150), pa.int64())})

    _, rows, truncated = run({"select": ["n"], "order_by": [{"field": "n"}], "limit": 5}, big)

    assert rows == [[0], [1], [2], [3], [4]]
    assert truncated is True


def test_exactly_at_the_limit_is_not_truncated() -> None:
    table = pa.table({"n": pa.array(range(5), pa.int64())})

    _, rows, truncated = run({"select": ["n"], "limit": 5}, table)

    assert len(rows) == 5
    assert truncated is False


def test_too_many_groups_is_an_error() -> None:
    table = pa.table({"g": pa.array(range(500), pa.int64())})

    with pytest.raises(ResultTooLargeError):
        run(
            {"group_by": [{"column": "g"}], "aggregations": [{"function": "count", "alias": "n"}]},
            table,
        )


# --- JSON safety ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("12345678901234567890"), 12345678901234567890),
        (Decimal("1.25"), 1.25),
        (Decimal("NaN"), None),
        (float("nan"), None),
        (float("inf"), None),
        (dt.date(2024, 1, 2), "2024-01-02"),
        (dt.datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05"),
        (dt.timedelta(minutes=2), 120.0),
        (True, True),
        (None, None),
    ],
)
def test_json_scalar_conversion(value: Any, expected: Any) -> None:
    assert to_json_scalar(value) == expected


def test_integer_sums_become_json_integers() -> None:
    _, rows, _ = run({"aggregations": [{"function": "sum", "column": "qty", "alias": "units"}]})

    assert rows == [[15]]  # DuckDB HUGEINT -> Arrow decimal(38,0) -> int
    json.dumps(rows, allow_nan=False)


def test_infinite_floats_are_returned_as_null() -> None:
    table = pa.table({"x": [1.0, float("inf"), float("-inf")]})

    _, rows, _ = run({"select": ["x"], "limit": 5}, table)

    assert rows == [[1.0], [None], [None]]
    json.dumps(rows, allow_nan=False)


# --- sandbox -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "COPY (SELECT 1) TO '/tmp/out.csv'",
        "ATTACH '/tmp/evil.db' AS evil",
        "INSTALL httpfs",
        "LOAD httpfs",
        "CREATE TABLE t AS SELECT 1",
        "SET enable_external_access = true",
        "PRAGMA version",
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE dataset",
    ],
)
def test_only_a_single_select_is_ever_executed(sql: str) -> None:
    with pytest.raises(RuntimeError, match="single SELECT"):
        execute(raw_query(sql), TABLE.select(["id"]), EXEC)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_parquet('/app/app/main.py')",
        "SELECT * FROM glob('/etc/*')",
        "SELECT * FROM read_text('/proc/self/environ')",
        "SELECT * FROM read_csv('http://169.254.169.254/latest/meta-data/')",
    ],
)
def test_file_and_network_access_is_blocked_even_inside_a_select(sql: str) -> None:
    with pytest.raises(QueryExecutionError):
        execute(raw_query(sql), TABLE.select(["id"]), EXEC)


def test_configuration_is_locked_inside_the_sandbox() -> None:
    query = raw_query(
        "SELECT current_setting('enable_external_access') AS ext, "
        "current_setting('lock_configuration') AS locked, "
        "current_setting('threads') AS threads"
    )

    raw = execute(query, TABLE.select(["id"]), EXEC)

    assert result_rows(raw.table) == [[False, True, 2]]


def test_runaway_query_is_interrupted() -> None:
    query = raw_query("SELECT count(*) FROM range(100000000000) t(i) WHERE i % 7 = 3")
    fast = ExecutionLimits(timeout_seconds=0.3, memory_limit_mb=256, threads=2)

    with pytest.raises(QueryTimeoutError, match=r"0\.3 seconds"):
        execute(query, TABLE.select(["id"]), fast)


def test_memory_cap_fails_fast_without_spilling() -> None:
    query = raw_query(
        "SELECT count(DISTINCT i::VARCHAR || 'padding-padding') FROM range(30000000) t(i)"
    )
    small = ExecutionLimits(timeout_seconds=60, memory_limit_mb=64, threads=2)

    with pytest.raises(QueryResourceLimitError):
        execute(query, TABLE.select(["id"]), small)


def test_only_referenced_columns_are_loaded(tmp_path: Path) -> None:
    path = tmp_path / "data.parquet"
    pq.write_table(TABLE, path)

    loaded = load_table(path, ("id", "amount"))

    assert loaded.column_names == ["id", "amount"]


def test_unreadable_parquet_is_a_data_error(tmp_path: Path) -> None:
    path = tmp_path / "data.parquet"
    path.write_bytes(b"not parquet")

    with pytest.raises(DatasetDataUnavailableError):
        load_table(path, ("id",))
