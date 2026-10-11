"""Property-based security tests: hostile column names and values never escape the
DSL/compiler boundary.

For generated column names (quotes, SQL keywords, Unicode, placeholders, whitespace)
and generated values, every plan must (1) compile to exactly one SELECT whose only
string literals are the compiler's own date-part tokens, (2) execute without error,
and (3) return the same answer as an independent pure-Python computation.
"""

import re
from collections import Counter
from typing import Any, Literal

import duckdb
import pyarrow as pa
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.services.analysis.compiler import CompiledQuery, CompilerLimits, compile_plan
from app.services.analysis.executor import ExecutionLimits, execute
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import result_rows
from app.services.analysis.types import DatasetSchema
from app.services.data.ingestion import normalize_column_names

EXEC = ExecutionLimits(timeout_seconds=10, memory_limit_mb=256, threads=1)
COMPILE = CompilerLimits(max_result_rows=1000, max_result_columns=50, max_plan_operations=50)
PROPERTY_SETTINGS = settings(
    max_examples=75, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)

NASTY = [
    'x"; DROP TABLE users; --',
    "'; DELETE FROM dataset; --",
    '"',
    "'",
    "select",
    "FROM",
    "group by",
    "NULL",
    "$p1",
    "?",
    "\\",
    "%",
    "_",
    "名前",
    "🚀 launch",
    "  spaced  out  ",
    "a" * 128,
    "Ünïcödé",
]
# Any text; NUL and surrogates excluded (upload validation rejects them).
SURROGATES: tuple[Literal["Cs"]] = ("Cs",)
CHARACTERS = st.characters(exclude_categories=SURROGATES, exclude_characters="\x00")
TEXT = st.text(alphabet=CHARACTERS, max_size=30)
RAW_NAMES = st.one_of(st.sampled_from(NASTY), TEXT)
VALUES = st.one_of(st.sampled_from(NASTY), TEXT)
_QUOTED_IDENTIFIER = re.compile(r'"(?:[^"]|"")*"')
_ALLOWED_LITERALS = {"'day'", "'week'", "'month'", "'quarter'", "'year'"}


def _schema(table: Any) -> DatasetSchema:
    return DatasetSchema.from_column_schema(
        [{"name": f.name, "dtype": str(f.type)} for f in table.schema]
    )


def _run(plan: dict[str, Any], table: Any) -> tuple[CompiledQuery, list[list[Any]]]:
    query = compile_plan(AnalysisPlan.model_validate(plan), _schema(table), COMPILE)
    raw = execute(query, table.select(list(query.source_columns)), EXEC)
    return query, result_rows(raw.table)


def _assert_sql_structure(sql: str) -> None:
    outside_identifiers = _QUOTED_IDENTIFIER.sub('""', sql)
    assert ";" not in outside_identifiers
    literals = set(re.findall(r"'[^']*'", outside_identifiers))
    assert literals <= _ALLOWED_LITERALS, literals
    statements = duckdb.connect(":memory:").extract_statements(sql)
    assert len(statements) == 1
    assert statements[0].type == duckdb.StatementType.SELECT


@PROPERTY_SETTINGS
@given(
    raw_names=st.lists(RAW_NAMES, min_size=2, max_size=2),
    values=st.lists(st.one_of(st.none(), VALUES), max_size=25),
    probe=VALUES,
)
def test_equality_filter_with_hostile_names_and_values(
    raw_names: list[str], values: list[str | None], probe: str
) -> None:
    key, weight = normalize_column_names(raw_names)
    table = pa.table(
        {key: pa.array(values, pa.string()), weight: pa.array(range(len(values)), pa.int64())}
    )
    plan = {
        "filters": [{"column": key, "op": "eq", "value": probe}],
        "aggregations": [
            {"function": "count", "alias": "n"},
            {"function": "sum", "column": weight, "alias": "total"},
        ],
    }

    query, rows = _run(plan, table)

    _assert_sql_structure(query.sql)
    matches = [i for i, value in enumerate(values) if value == probe]
    assert rows == [[len(matches), sum(matches) if matches else None]]


@PROPERTY_SETTINGS
@given(
    raw_name=RAW_NAMES,
    values=st.lists(st.one_of(st.none(), VALUES), max_size=25),
    needle=st.text(
        alphabet=CHARACTERS,
        min_size=1,
        max_size=5,
    ),
)
def test_text_search_is_literal_for_any_needle(
    raw_name: str, values: list[str | None], needle: str
) -> None:
    [name] = normalize_column_names([raw_name])
    table = pa.table({name: pa.array(values, pa.string())})

    query, rows = _run(
        {
            "filters": [{"column": name, "op": "contains", "value": needle}],
            "aggregations": [{"function": "count", "alias": "n"}],
        },
        table,
    )

    _assert_sql_structure(query.sql)
    assert rows == [[sum(1 for v in values if v is not None and needle in v)]]


@PROPERTY_SETTINGS
@given(raw_name=RAW_NAMES, values=st.lists(st.one_of(st.none(), VALUES), min_size=1, max_size=40))
def test_grouping_by_hostile_column_matches_a_counter(
    raw_name: str, values: list[str | None]
) -> None:
    [name] = normalize_column_names([raw_name])
    table = pa.table({name: pa.array(values, pa.string())})
    alias = "n" if name.casefold() != "n" else "row_count"  # output names are case-insensitive

    query, rows = _run(
        {"group_by": [{"column": name}], "aggregations": [{"function": "count", "alias": alias}]},
        table,
    )

    _assert_sql_structure(query.sql)
    assert {row[0]: row[1] for row in rows} == dict(Counter(values))


# --- random plans over a hostile schema --------------------------------------------------------

HOSTILE_TABLE = pa.table(
    {
        'amount"; DROP TABLE users; --': pa.array([1.5, None, 3.0, 4.25], pa.float64()),
        "select": pa.array([1, 2, None, 4], pa.int64()),
        "名前 'quoted'": pa.array(["a", "b'c", None, "a"], pa.string()),
        "$p1": pa.array([True, False, True, None], pa.bool_()),
    }
)
NUMERIC_COLUMNS = ['amount"; DROP TABLE users; --', "select"]
ALL_COLUMNS = [*NUMERIC_COLUMNS, "名前 'quoted'", "$p1"]


@st.composite
def hostile_plans(draw: st.DrawFn) -> dict[str, Any]:
    filters = []
    for column in draw(st.lists(st.sampled_from(ALL_COLUMNS), max_size=3)):
        if column in NUMERIC_COLUMNS:
            op = draw(st.sampled_from(["eq", "ne", "gt", "gte", "lt", "lte"]))
            filters.append({"column": column, "op": op, "value": draw(st.integers(-5, 5))})
        elif column == "$p1":
            filters.append({"column": column, "op": "eq", "value": draw(st.booleans())})
        else:
            op = draw(st.sampled_from(["eq", "contains", "starts_with", "ends_with"]))
            filters.append({"column": column, "op": op, "value": draw(VALUES.filter(bool))})
    if draw(st.booleans()):
        aggregations = [
            {"function": fn, "column": draw(st.sampled_from(NUMERIC_COLUMNS)), "alias": f"a{i}"}
            for i, fn in enumerate(
                draw(
                    st.lists(
                        st.sampled_from(["sum", "avg", "min", "max", "stddev", "median"]),
                        min_size=1,
                        max_size=3,
                    )
                )
            )
        ]
        group_by = [
            {"column": c}
            for c in draw(st.lists(st.sampled_from(ALL_COLUMNS), max_size=2, unique=True))
        ]
        return {"filters": filters, "group_by": group_by, "aggregations": aggregations}
    select = draw(st.lists(st.sampled_from(ALL_COLUMNS), min_size=1, max_size=4, unique=True))
    order = [{"field": c, "direction": draw(st.sampled_from(["asc", "desc"]))} for c in select[:2]]
    return {
        "select": select,
        "filters": filters,
        "order_by": order,
        "limit": draw(st.integers(1, 10)),
    }


@PROPERTY_SETTINGS
@given(plan=hostile_plans())
def test_random_plans_over_hostile_schema_compile_to_one_safe_select(plan: dict[str, Any]) -> None:
    query, rows = _run(plan, HOSTILE_TABLE)

    _assert_sql_structure(query.sql)
    assert all(len(row) == len(query.output_columns) for row in rows)
