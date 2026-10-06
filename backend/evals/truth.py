"""Independent ground truth: expected answers computed from the raw CSV in plain Python.

Nothing here shares code with the analytical engine (no DuckDB, no Arrow, no compiler),
so an engine bug cannot hide in both places. Semantics follow the documented engine
rules (docs/analytics-engine.md): aggregates ignore missing values, ``count`` without a
column counts rows, missing values form their own group unless excluded. For a top-N
question (a ``limit``) the missing group is excluded, as the workflow's answer rule does.
"""

import csv
import statistics
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Value = float | str | None
Row = dict[str, str]


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TruthFilter(_Spec):
    column: str
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "is_null", "is_not_null"]
    value: Any = None


class TruthSpec(_Spec):
    """What the answer to a case's question is, stated independently of any plan."""

    aggregate: Literal["count", "sum", "avg", "median", "min", "max"]
    column: str | None = None  # None: count rows
    group_by: str | None = None
    filters: list[TruthFilter] = []
    order: Literal["asc", "desc"] | None = None  # by the aggregate value
    limit: int | None = None
    exclude_missing_groups: bool | None = None  # default: excluded for top-N (a limit)


def load_rows(path: Path) -> list[Row]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def numeric_columns(rows: Sequence[Row]) -> set[str]:
    """Columns whose every present value is a number."""
    if not rows:
        return set()
    return {
        name
        for name in rows[0]
        if all(_number(row[name]) is not None for row in rows if row[name] != "")
    }


def cell(row: Row, column: str, numeric: set[str]) -> Value:
    raw = row[column]
    if raw == "":
        return None
    return _number(raw) if column in numeric else raw


def _matches(row: Row, flt: TruthFilter, numeric: set[str]) -> bool:
    value = cell(row, flt.column, numeric)
    if flt.op == "is_null":
        return value is None
    if flt.op == "is_not_null":
        return value is not None
    if value is None:  # SQL semantics: a missing value never matches a comparison
        return False
    wanted = [flt.value] if flt.op != "in" else list(flt.value)
    wanted = [float(w) if flt.column in numeric else w for w in wanted]
    comparisons: dict[str, Callable[[Any, Any], bool]] = {
        "eq": lambda a, b: a == b,
        "ne": lambda a, b: a != b,
        "gt": lambda a, b: a > b,
        "gte": lambda a, b: a >= b,
        "lt": lambda a, b: a < b,
        "lte": lambda a, b: a <= b,
    }
    if flt.op == "in":
        return value in wanted
    return comparisons[flt.op](value, wanted[0])


def _aggregate(spec: TruthSpec, rows: list[Row], numeric: set[str]) -> float | None:
    if spec.column is None:
        return float(len(rows))
    values = [cell(row, spec.column, numeric) for row in rows]
    present = [v for v in values if v is not None]
    if spec.aggregate == "count":
        return float(len(present))
    if not present:
        return None
    numbers = [float(v) for v in present if v is not None]  # numeric columns only
    functions: dict[str, Callable[[list[float]], float]] = {
        "sum": sum,
        "avg": statistics.fmean,
        "median": statistics.median,
        "min": min,
        "max": max,
    }
    return functions[spec.aggregate](numbers)


def expected_answer(spec: TruthSpec, rows: Sequence[Row]) -> list[tuple[Value, float | None]]:
    """[(group key or None for an overall figure, value)], in answer order."""
    numeric = numeric_columns(rows)
    selected = [row for row in rows if all(_matches(row, f, numeric) for f in spec.filters)]
    if spec.group_by is None:
        return [(None, _aggregate(spec, selected, numeric))]

    groups: dict[Value, list[Row]] = {}
    for row in selected:
        groups.setdefault(cell(row, spec.group_by, numeric), []).append(row)
    exclude_missing = (
        spec.exclude_missing_groups
        if spec.exclude_missing_groups is not None
        else spec.limit is not None
    )
    if exclude_missing:
        groups.pop(None, None)
    answer = [(key, _aggregate(spec, members, numeric)) for key, members in groups.items()]
    if spec.order is None:  # the engine's default order: group keys ascending, missing last
        answer.sort(key=lambda item: (item[0] is None, item[0] if item[0] is not None else 0))
    else:
        answer.sort(key=lambda item: item[1] if item[1] is not None else float("-inf"))
        if spec.order == "desc":
            answer.reverse()
    return answer[: spec.limit] if spec.limit is not None else answer
