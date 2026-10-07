"""Independent ground truth: expected answers computed from the raw CSV in plain Python.

Nothing here shares code with the analytical engine (no DuckDB, no Arrow, no compiler),
so an engine bug cannot hide in both places. Semantics follow the documented engine
rules (docs/analytics-engine.md): aggregates ignore missing values, ``count`` without a
column counts rows, missing values form their own group unless excluded. For a top-N
question (a ``limit``) the missing group is excluded, as the workflow's answer rule does.
"""

import csv
import math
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
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "between", "is_null", "is_not_null"]
    value: Any = None  # "in": a list; "between": [low, high]


class TruthMeasure(_Spec):
    """A value computed from two aggregates of the same kind (or a share of the total).

    ``ratio``: value_filters / baseline_filters (x 100 with ``percent``);
    ``difference``: value - baseline; ``percent_change``: (value - baseline) / |baseline| x 100;
    ``share_of_total``: each group's aggregate / the sum over the groups x 100.
    Empty filters select all rows (e.g. the total in a ratio).
    """

    kind: Literal["ratio", "share_of_total", "difference", "percent_change"]
    value_filters: list[TruthFilter] = []
    baseline_filters: list[TruthFilter] = []
    percent: bool = True


class TruthSpec(_Spec):
    """What the answer to a case's question is, stated independently of any plan."""

    aggregate: Literal["count", "sum", "avg", "median", "min", "max", "correlation"]
    column: str | None = None  # None: count rows
    other_column: str | None = None  # correlation only
    group_by: str | None = None
    filters: list[TruthFilter] = []
    measure: TruthMeasure | None = None
    order: Literal["asc", "desc"] | None = None  # by the answer value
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
    wanted = list(flt.value) if flt.op in ("in", "between") else [flt.value]
    wanted = [float(w) if flt.column in numeric else w for w in wanted]
    if flt.op == "between":  # ISO dates compare correctly as strings
        return bool(wanted[0] <= value <= wanted[1])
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


def _correlation(spec: TruthSpec, rows: list[Row], numeric: set[str]) -> tuple[float | None, int]:
    """(Pearson r over complete pairs, number of pairs); r is None if undefined."""
    assert spec.column is not None  # noqa: S101 - a correlation spec names both columns
    assert spec.other_column is not None  # noqa: S101
    pairs = [
        (float(x), float(y))
        for x, y in (
            (cell(r, spec.column, numeric), cell(r, spec.other_column, numeric)) for r in rows
        )
        if x is not None and y is not None
    ]
    if len(pairs) < 2:
        return None, len(pairs)
    try:
        return statistics.correlation(*zip(*pairs, strict=True)), len(pairs)
    except statistics.StatisticsError:  # a column that does not vary
        return None, len(pairs)


def _aggregate(spec: TruthSpec, rows: list[Row], numeric: set[str]) -> float | None:
    if spec.aggregate == "correlation":
        return _correlation(spec, rows, numeric)[0]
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


def _subset(rows: list[Row], filters: list[TruthFilter], numeric: set[str]) -> list[Row]:
    return [row for row in rows if all(_matches(row, f, numeric) for f in filters)]


def _value(spec: TruthSpec, rows: list[Row], numeric: set[str]) -> float | None:
    """The answer for one group (or overall); shares are finished in ``expected_answer``."""
    measure = spec.measure
    if measure is None or measure.kind == "share_of_total":
        return _aggregate(spec, rows, numeric)
    value = _aggregate(spec, _subset(rows, measure.value_filters, numeric), numeric)
    baseline = _aggregate(spec, _subset(rows, measure.baseline_filters, numeric), numeric)
    if value is None or baseline is None:
        return None
    if measure.kind == "difference":
        return value - baseline
    if baseline == 0:
        return None
    if measure.kind == "ratio":
        return value / baseline * (100 if measure.percent else 1)
    return (value - baseline) / abs(baseline) * 100


def _groups(spec: TruthSpec, selected: list[Row], numeric: set[str]) -> dict[Value, list[Row]]:
    assert spec.group_by is not None  # noqa: S101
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
    return groups


def expected_pairs(spec: TruthSpec, rows: Sequence[Row]) -> dict[Value, int]:
    """For a correlation: the number of complete pairs per group (key None overall)."""
    numeric = numeric_columns(rows)
    selected = _subset(list(rows), spec.filters, numeric)
    if spec.group_by is None:
        return {None: _correlation(spec, selected, numeric)[1]}
    return {
        key: _correlation(spec, members, numeric)[1]
        for key, members in _groups(spec, selected, numeric).items()
    }


def expected_answer(spec: TruthSpec, rows: Sequence[Row]) -> list[tuple[Value, float | None]]:
    """[(group key or None for an overall figure, value)], in answer order."""
    numeric = numeric_columns(rows)
    selected = _subset(list(rows), spec.filters, numeric)
    if spec.group_by is None:
        return [(None, _value(spec, selected, numeric))]

    groups = _groups(spec, selected, numeric)
    answer = [(key, _value(spec, members, numeric)) for key, members in groups.items()]
    if spec.measure is not None and spec.measure.kind == "share_of_total":
        # Of the total over the groups kept, computed before any limit (like the engine).
        total = math.fsum(value for _, value in answer if value is not None)
        answer = [
            (key, value / total * 100 if value is not None and total else None)
            for key, value in answer
        ]
    if spec.order is None:  # the engine's default order: group keys ascending, missing last
        answer.sort(key=lambda item: (item[0] is None, item[0] if item[0] is not None else 0))
    else:
        answer.sort(key=lambda item: item[1] if item[1] is not None else float("-inf"))
        if spec.order == "desc":
            answer.reverse()
    return answer[: spec.limit] if spec.limit is not None else answer
