"""Deterministic dataset profiling with pyarrow.compute.

Exact on the full table: row count, missing counts, min/max, mean.
On a seeded random sample when the table exceeds ``sample_rows``: distinct
counts, top values, quantiles, standard deviation, duplicates, date detection.
The profile is compact JSON (bounded top-k and samples): it is metadata, not data.
"""

import datetime as dt
import math
import random
import re
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from app.schemas.datasets import (
    ColumnProfile,
    DatasetProfile,
    DatetimeStats,
    NumericStats,
    SemanticType,
    ValueCount,
)

TOP_K = 10
SAMPLE_VALUES = 5
MAX_VALUE_LENGTH = 100
DATETIME_PROBE_SIZE = 500
DATETIME_MATCH_RATIO = 0.95
ID_UNIQUE_RATIO = 0.99
ID_MIN_ROWS = 20
HIGH_MISSING_PCT = 50.0

_ID_NAME = re.compile(r"(^id$|^id_|_id$|uuid|guid|(^|_)(key|code|number|no)$)", re.IGNORECASE)
_TARGET_NAMES = {
    "target", "label", "class", "outcome", "y", "churn", "churned",
    "converted", "conversion", "fraud", "is_fraud", "default", "defaulted", "survived",
}  # fmt: skip
_BOOLEAN_TOKENS = {"true", "false", "yes", "no", "y", "n", "t", "f", "0", "1"}
_DATE_FORMATS = ("%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y")
_NAME_TARGET_REASON = "column name suggests a prediction target"


def profile_table(table: Any, *, sample_rows: int, seed: int = 0) -> DatasetProfile:
    total_rows = int(table.num_rows)
    sampled = total_rows > sample_rows
    if sampled:
        # Seeded, non-cryptographic RNG on purpose: reproducible statistical sampling.
        rng = random.Random(seed)  # noqa: S311
        indices = sorted(rng.sample(range(total_rows), sample_rows))
        sample = table.take(pa.array(indices))
    else:
        sample = table

    columns = [
        _profile_column(name, table.column(name), sample.column(name), total_rows)
        for name in table.column_names
    ]
    duplicates = _duplicate_rows(sample)
    return DatasetProfile(
        row_count=total_rows,
        column_count=int(table.num_columns),
        sampled=sampled,
        sample_size=int(sample.num_rows),
        duplicate_row_count=duplicates,
        memory_bytes=int(table.nbytes),
        columns=columns,
        likely_id_columns=[c.name for c in columns if c.is_likely_id],
        likely_datetime_columns=[c.name for c in columns if c.semantic_type == "datetime"],
        potential_target_columns=_rank_targets(columns),
        warnings=_warnings(columns, duplicates, sampled),
    )


def _profile_column(name: str, full: Any, sample: Any, total_rows: int) -> ColumnProfile:
    arrow_type = full.type
    missing = int(full.null_count)
    values = pc.drop_null(sample)
    non_null = len(values)
    unique = int(pc.count_distinct(values).as_py()) if non_null else 0
    unique_ratio = unique / non_null if non_null else 0.0

    is_numeric = pa.types.is_integer(arrow_type) or pa.types.is_floating(arrow_type)
    is_temporal = pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type)
    is_string = pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type)

    detected_format = _detect_datetime_format(values) if is_string and non_null else None
    is_likely_id = _is_likely_id(name, arrow_type, missing, total_rows, non_null, unique_ratio)
    semantic = _semantic_type(
        arrow_type, values, unique, unique_ratio, is_likely_id, detected_format is not None
    )
    target_reason = _target_reason(name, semantic)

    return ColumnProfile(
        name=name,
        dtype=str(arrow_type),
        semantic_type=semantic,
        missing_count=missing,
        missing_pct=_pct(missing, total_rows),
        unique_count=unique,
        unique_pct=_pct(unique, non_null),
        is_likely_id=is_likely_id,
        is_potential_target=target_reason is not None,
        target_reason=target_reason,
        numeric=_numeric_stats(full, values) if is_numeric and non_null else None,
        datetime=_datetime_stats(full, values, detected_format, is_temporal),
        top_values=_top_values(values) if semantic in ("categorical", "boolean") else None,
        sample_values=_sample_values(values),
    )


# --- classification ----------------------------------------------------------------


def _is_likely_id(
    name: str, arrow_type: Any, missing: int, total_rows: int, non_null: int, unique_ratio: float
) -> bool:
    if not (pa.types.is_integer(arrow_type) or pa.types.is_string(arrow_type)):
        return False
    if non_null == 0 or missing > total_rows * 0.01:
        return False
    if _ID_NAME.search(name):
        return unique_ratio >= 0.95
    # Without an ID-like name, only near-unique *text* counts (e.g. emails, UUIDs).
    # Unique integers without such a name are usually measurements, not identifiers.
    return (
        pa.types.is_string(arrow_type)
        and non_null >= ID_MIN_ROWS
        and unique_ratio >= ID_UNIQUE_RATIO
    )


def _semantic_type(
    arrow_type: Any,
    values: Any,
    unique: int,
    unique_ratio: float,
    is_likely_id: bool,
    looks_like_datetime: bool,
) -> SemanticType:
    if is_likely_id:
        return "id"
    if pa.types.is_boolean(arrow_type):
        return "boolean"
    if pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type):
        return "datetime"
    is_int_or_text = pa.types.is_integer(arrow_type) or pa.types.is_string(arrow_type)
    if is_int_or_text and unique == 2 and _distinct_lowercase(values) <= _BOOLEAN_TOKENS:
        return "boolean"
    if pa.types.is_integer(arrow_type) or pa.types.is_floating(arrow_type):
        return "numeric"
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        if looks_like_datetime:
            return "datetime"
        return "categorical" if unique <= 20 or unique_ratio <= 0.5 else "text"
    return "other"


def _target_reason(name: str, semantic: SemanticType) -> str | None:
    if semantic in ("id", "datetime", "text"):
        return None
    if name.strip().lower() in _TARGET_NAMES:
        return _NAME_TARGET_REASON
    if semantic == "boolean":
        return "binary column"
    return None


def _rank_targets(columns: list[ColumnProfile]) -> list[str]:
    """Name-based candidates (strongest signal) first, then other binary columns."""
    candidates = [c for c in columns if c.is_potential_target]
    by_name = [c.name for c in candidates if c.target_reason == _NAME_TARGET_REASON]
    return by_name + [c.name for c in candidates if c.target_reason != _NAME_TARGET_REASON]


def _distinct_lowercase(values: Any) -> set[str]:
    return {str(v).strip().lower() for v in pc.unique(values).to_pylist()}


def _detect_datetime_format(values: Any) -> str | None:
    probe = [str(v).strip() for v in values.slice(0, DATETIME_PROBE_SIZE).to_pylist()]
    if not probe:
        return None
    iso_hits = sum(1 for v in probe if _parses_iso(v))
    if iso_hits / len(probe) >= DATETIME_MATCH_RATIO:
        return "ISO 8601"
    for fmt in _DATE_FORMATS:
        hits = sum(1 for v in probe if _parses(v, fmt))
        if hits / len(probe) >= DATETIME_MATCH_RATIO:
            return fmt
    return None


def _parses_iso(value: str) -> bool:
    # Require a separator: fromisoformat also accepts compact "20240101", which is
    # more often a code or number stored as text than a date.
    if not any(sep in value for sep in "-:"):
        return False
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _parses(value: str, fmt: str) -> bool:
    try:
        dt.datetime.strptime(value, fmt)  # format detection only; timezone irrelevant
    except ValueError:
        return False
    return True


# --- statistics -------------------------------------------------------------------


def _numeric_stats(full: Any, values: Any) -> NumericStats:
    min_max = pc.min_max(full).as_py()
    quantiles = pc.quantile(values, q=[0.25, 0.5, 0.75]).to_pylist()
    return NumericStats(
        min=_finite(min_max["min"]),
        max=_finite(min_max["max"]),
        mean=_finite(pc.mean(full).as_py()),
        median=_finite(quantiles[1]),
        std=_finite(pc.stddev(values, ddof=1).as_py()) if len(values) > 1 else None,
        q25=_finite(quantiles[0]),
        q75=_finite(quantiles[2]),
    )


def _datetime_stats(
    full: Any, values: Any, detected_format: str | None, is_temporal: bool
) -> DatetimeStats | None:
    if is_temporal:
        min_max = pc.min_max(full).as_py()
        return DatetimeStats(min=_iso(min_max["min"]), max=_iso(min_max["max"]))
    if detected_format is not None:
        # Text dates: report the lexical range only when it is also chronological (ISO).
        if detected_format == "ISO 8601":
            min_max = pc.min_max(values).as_py()
            return DatetimeStats(
                min=min_max["min"], max=min_max["max"], detected_format=detected_format
            )
        return DatetimeStats(min=None, max=None, detected_format=detected_format)
    return None


def _top_values(values: Any) -> list[ValueCount]:
    counts = pc.value_counts(values).to_pylist()
    counts.sort(key=lambda item: (-item["counts"], str(item["values"])))
    return [
        ValueCount(value=_short(item["values"]), count=int(item["counts"]))
        for item in counts[:TOP_K]
    ]


def _sample_values(values: Any) -> list[str]:
    distinct = pc.unique(values.slice(0, 1000)).to_pylist()
    return [_short(value) for value in distinct[:SAMPLE_VALUES]]


def _duplicate_rows(table: Any) -> int | None:
    try:
        distinct = table.group_by(table.column_names).aggregate([]).num_rows
    except (pa.ArrowNotImplementedError, pa.ArrowInvalid):
        return None  # a column type Arrow cannot hash
    return int(table.num_rows - distinct)


def _warnings(columns: list[ColumnProfile], duplicates: int | None, sampled: bool) -> list[str]:
    warnings = []
    if sampled:
        warnings.append("Distribution statistics were computed on a random sample.")
    if duplicates:
        scope = " in the sample" if sampled else ""
        warnings.append(f"{duplicates} duplicate rows{scope}.")
    for column in columns:
        if column.missing_pct == 100.0:
            warnings.append(f"Column '{column.name}' is entirely empty.")
        elif column.missing_pct >= HIGH_MISSING_PCT:
            warnings.append(f"Column '{column.name}' is {column.missing_pct}% missing.")
        elif column.unique_count == 1:
            warnings.append(f"Column '{column.name}' has a single constant value.")
    return warnings


# --- JSON-safe conversions -----------------------------------------------------------


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, dt.date) else None


def _short(value: Any) -> str:
    text = value.isoformat() if isinstance(value, dt.date) else str(value)
    return text if len(text) <= MAX_VALUE_LENGTH else text[: MAX_VALUE_LENGTH - 1] + "…"


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 2) if whole else 0.0
