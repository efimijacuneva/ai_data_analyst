"""Profiling correctness. Expected values are computed independently with the
standard library (statistics module) rather than with the code under test."""

import datetime as dt
import json
import statistics

import pyarrow as pa
import pytest

from app.schemas.datasets import ColumnProfile, DatasetProfile
from app.services.data.profiling import profile_table


def _col(profile: DatasetProfile, name: str) -> ColumnProfile:
    return next(c for c in profile.columns if c.name == name)


def test_numeric_statistics_match_the_statistics_module() -> None:
    values = [3.0, 1.0, 4.0, 1.0, 5.0, 9.0, 2.0, 6.0]
    profile = profile_table(pa.table({"x": values}), sample_rows=1000)

    stats = _col(profile, "x").numeric
    assert stats is not None
    assert stats.min == 1.0
    assert stats.max == 9.0
    assert stats.mean == pytest.approx(statistics.mean(values))
    assert stats.median == pytest.approx(statistics.median(values))
    assert stats.std == pytest.approx(statistics.stdev(values))
    q25, _, q75 = statistics.quantiles(values, n=4, method="inclusive")
    assert stats.q25 == pytest.approx(q25)
    assert stats.q75 == pytest.approx(q75)


def test_missing_values_and_percentages() -> None:
    table = pa.table({"a": [1, None, 3, None], "b": ["x", "y", None, "z"]})

    profile = profile_table(table, sample_rows=1000)

    assert (_col(profile, "a").missing_count, _col(profile, "a").missing_pct) == (2, 50.0)
    assert (_col(profile, "b").missing_count, _col(profile, "b").missing_pct) == (1, 25.0)
    assert "Column 'a' is 50.0% missing." in profile.warnings


def test_duplicate_rows_are_counted() -> None:
    table = pa.table({"a": [1, 1, 2, 1], "b": ["x", "x", "y", "x"]})

    profile = profile_table(table, sample_rows=1000)

    assert profile.duplicate_row_count == 2
    assert "2 duplicate rows." in profile.warnings


def test_categorical_top_values_are_ordered_by_frequency() -> None:
    table = pa.table({"region": ["North", "South", "North", "East", "North", "South"]})

    column = _col(profile_table(table, sample_rows=1000), "region")

    assert column.semantic_type == "categorical"
    assert column.unique_count == 3
    assert [(v.value, v.count) for v in column.top_values or []] == [
        ("North", 3),
        ("South", 2),
        ("East", 1),
    ]


def test_id_columns_are_detected_by_name_and_uniqueness() -> None:
    n = 50
    table = pa.table(
        {
            "customer_id": list(range(n)),
            "email": [f"user{i}@example.com" for i in range(n)],
            "quantity": list(range(n)),  # unique, but a measurement: not an id
            "segment": ["a", "b"] * (n // 2),
        }
    )

    profile = profile_table(table, sample_rows=1000)

    assert profile.likely_id_columns == ["customer_id", "email"]
    assert _col(profile, "customer_id").semantic_type == "id"
    assert _col(profile, "quantity").semantic_type == "numeric"


def test_potential_targets_are_detected() -> None:
    table = pa.table(
        {
            "customer_id": list(range(30)),
            "churned": ["yes", "no", "no"] * 10,
            "is_premium": [True, False, False] * 10,
            "monthly_charges": [float(i) for i in range(30)],
        }
    )

    profile = profile_table(table, sample_rows=1000)

    assert profile.potential_target_columns == ["churned", "is_premium"]
    assert _col(profile, "churned").target_reason == "column name suggests a prediction target"
    assert _col(profile, "is_premium").target_reason == "binary column"
    assert _col(profile, "churned").semantic_type == "boolean"


def test_zero_one_integer_column_is_boolean() -> None:
    column = _col(profile_table(pa.table({"flag": [0, 1, 1, 0]}), sample_rows=1000), "flag")

    assert column.semantic_type == "boolean"
    assert column.is_potential_target is True


def test_native_and_textual_datetime_columns() -> None:
    table = pa.table(
        {
            "ts": pa.array([dt.datetime(2024, 1, 1), dt.datetime(2024, 3, 1)]),
            "iso_text": ["2024-01-05", "2024-02-10"],
            "eu_text": ["05.01.2024", "10.02.2024"],
            "not_a_date": ["20240101", "20240102"],
        }
    )

    profile = profile_table(table, sample_rows=1000)

    assert profile.likely_datetime_columns == ["ts", "iso_text", "eu_text"]
    ts = _col(profile, "ts").datetime
    assert ts is not None
    assert (ts.min, ts.max) == ("2024-01-01T00:00:00", "2024-03-01T00:00:00")
    iso = _col(profile, "iso_text").datetime
    assert iso is not None
    assert (iso.min, iso.max, iso.detected_format) == ("2024-01-05", "2024-02-10", "ISO 8601")
    eu = _col(profile, "eu_text").datetime
    assert eu is not None
    assert eu.detected_format == "%d.%m.%Y"
    assert _col(profile, "not_a_date").semantic_type != "datetime"


def test_high_cardinality_text_is_text_not_categorical() -> None:
    notes = [f"free text note number {i}" for i in range(40)]

    column = _col(profile_table(pa.table({"note": notes}), sample_rows=1000), "note")

    assert column.semantic_type in ("text", "id")
    assert column.top_values is None
    assert len(column.sample_values) == 5


def test_large_tables_are_sampled_but_exact_counts_stay_exact() -> None:
    n = 5000
    values = [None if i % 10 == 0 else i for i in range(n)]
    table = pa.table({"v": values, "g": [i % 3 for i in range(n)]})

    profile = profile_table(table, sample_rows=1000, seed=7)

    assert profile.sampled is True
    assert profile.sample_size == 1000
    assert profile.row_count == n
    column = _col(profile, "v")
    assert column.missing_count == n // 10  # exact, from the full column
    assert column.numeric is not None
    assert column.numeric.min == 1  # exact
    assert column.numeric.max == n - 1  # exact
    assert "Distribution statistics were computed on a random sample." in profile.warnings


def test_sampling_is_deterministic_for_a_seed() -> None:
    table = pa.table({"v": list(range(5000))})

    first = profile_table(table, sample_rows=1000, seed=3)
    second = profile_table(table, sample_rows=1000, seed=3)

    assert first == second


def test_profile_is_strict_json_even_with_nan_and_infinity() -> None:
    table = pa.table({"x": [1.0, float("nan"), float("inf"), None], "e": pa.nulls(4, pa.string())})

    profile = profile_table(table, sample_rows=1000)

    # allow_nan=False raises on NaN/Infinity, which PostgreSQL JSONB also rejects.
    json.dumps(profile.model_dump(mode="json"), allow_nan=False)
    assert "Column 'e' is entirely empty." in profile.warnings


def test_long_values_are_truncated_in_profile() -> None:
    column = _col(profile_table(pa.table({"t": ["x" * 500]}), sample_rows=1000), "t")

    assert all(len(v) <= 100 for v in column.sample_values)


def test_name_based_targets_rank_before_other_binary_columns() -> None:
    table = pa.table({"has_streaming": ["Yes", "No"] * 10, "churned": ["No", "Yes"] * 10})

    profile = profile_table(table, sample_rows=1000)

    assert profile.potential_target_columns == ["churned", "has_streaming"]
