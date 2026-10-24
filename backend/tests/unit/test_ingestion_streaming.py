"""Spreadsheet reading in chunks: the same columns as one pass over all rows, in bounded memory.

``_reference_columns`` is the previous implementation (every row held as Python objects,
then one ``_to_arrow_array`` per column) and serves as the oracle.
"""

import datetime as dt
import tracemalloc
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.services.data import ingestion
from app.services.data.errors import DatasetLimitExceededError, EmptyDatasetError
from app.services.data.formats import FileFormat
from app.services.data.ingestion import (
    IngestionLimits,
    _to_arrow_array,
    _trim_trailing_empty,
    collect_columns,
    ingest,
)
from tests.factories import xlsx_bytes

LIMITS = IngestionLimits(max_rows=1000, max_columns=50)
PROPERTY_SETTINGS = settings(
    max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)


def _reference_columns(
    rows: Iterable[Sequence[Any]], limits: IngestionLimits
) -> tuple[list[Any], list[Any]]:
    header: list[Any] | None = None
    data: list[list[Any]] = []
    for raw in rows:
        row = _trim_trailing_empty(raw)
        if not row:
            continue
        if len(row) > limits.max_columns:
            raise DatasetLimitExceededError("columns")
        if header is None:
            header = row
            continue
        if len(data) >= limits.max_rows:
            raise DatasetLimitExceededError("rows")
        data.append(row)
    if header is None or not data:
        raise EmptyDatasetError()
    width = max([len(header), *(len(row) for row in data)])
    header = [*header, *[None] * (width - len(header))]
    return header, [
        _to_arrow_array([row[i] if i < len(row) else None for row in data]) for i in range(width)
    ]


def _outcome(function: Any, rows: list[list[Any]], limits: IngestionLimits, **kw: Any) -> Any:
    try:
        return function(rows, limits, **kw)
    except (EmptyDatasetError, DatasetLimitExceededError) as exc:
        return type(exc)


def _assert_same(actual: Any, expected: Any) -> None:
    # Arrays are compared as Arrow data: Arrow can produce values Python cannot represent
    # (a number next to a date becomes a date, possibly before year 1).
    if isinstance(expected, type):
        assert actual is expected
        return
    assert actual[0] == expected[0]
    assert [(a.type, len(a)) for a in actual[1]] == [(e.type, len(e)) for e in expected[1]]
    assert all(a.equals(e) for a, e in zip(actual[1], expected[1], strict=True))


# Cells as openpyxl returns them (it reads 1 as int and 2.5 as float), plus blanks.
BLANK = st.sampled_from([None, "", "  "])
KINDS: dict[str, st.SearchStrategy[Any]] = {
    "int": st.integers(-(10**6), 10**6),
    "number": st.one_of(st.integers(-1000, 1000), st.floats(-1e6, 1e6, allow_nan=False)),
    "text": st.text(max_size=4),
    "date": st.dates(),
    "when": st.one_of(st.dates(), st.datetimes()),
    "flag": st.booleans(),
    "time": st.times(),
}
ANY_CELL = st.one_of(
    BLANK,
    *KINDS.values(),
    st.integers(2**63, 2**70),  # too large for int64: the column becomes text
)


@st.composite
def sheets(draw: st.DrawFn) -> list[list[Any]]:
    width = draw(st.integers(1, 4))
    kinds = [draw(st.sampled_from(sorted(KINDS))) for _ in range(width)]
    noisy = [draw(st.booleans()) for _ in range(width)]  # a noisy column mixes in any cell
    rows: list[list[Any]] = [[f"c{i}" for i in range(draw(st.integers(1, width)))]]
    for _ in range(draw(st.integers(0, 14))):
        if draw(st.integers(0, 9)) == 0:
            rows.append([None] * width)  # a blank row
            continue
        cells = []
        for kind, noise in zip(kinds, noisy, strict=True):
            options = [KINDS[kind], KINDS[kind], BLANK] + ([ANY_CELL] if noise else [])
            cells.append(draw(st.one_of(*options)))
        rows.append(cells[: draw(st.integers(1, width))])  # ragged widths, as in real files
    return rows


@PROPERTY_SETTINGS
@given(
    rows=sheets(),
    chunk_cells=st.sampled_from([1, 2, 3, 5, 8, 100_000]),
    limits=st.sampled_from([LIMITS, IngestionLimits(max_rows=6, max_columns=3)]),
)
def test_chunked_columns_equal_a_single_pass(
    rows: list[list[Any]], chunk_cells: int, limits: IngestionLimits
) -> None:
    expected = _outcome(_reference_columns, rows, limits)

    _assert_same(_outcome(collect_columns, rows, limits, chunk_cells=chunk_cells), expected)


@pytest.mark.parametrize(
    ("cells", "expected_type", "expected"),
    [
        # Whole numbers read before a text value still read as "1", not "1.0".
        ([1, 2.5, "x"], pa.string(), ["1", "2.5", "x"]),
        ([1, 2.5, 3], pa.float64(), [1.0, 2.5, 3.0]),
        # A date before a datetime keeps the time of the datetime (no silent date32).
        ([dt.date(2024, 1, 1), dt.datetime(2024, 1, 2, 15, 45)], pa.timestamp("us"),
         [dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 2, 15, 45)]),
        # As text, every cell is written as it was (the date stays a date).
        ([dt.date(2024, 1, 1), dt.datetime(2024, 1, 2, 15, 45), "x"], pa.string(),
         ["2024-01-01", "2024-01-02 15:45:00", "x"]),
        ([None, "  ", 5], pa.int64(), [None, None, 5]),
        ([True, 1], pa.string(), ["True", "1"]),
        ([2**70, 1], pa.string(), [str(2**70), "1"]),
        # Arrow alone would read the 0 as a date (1970-01-01); the column becomes exact text.
        ([False, dt.date(2000, 1, 1), 0], pa.string(), ["False", "2000-01-01", "0"]),
        ([dt.date(2000, 1, 1), 0], pa.string(), ["2000-01-01", "0"]),
        ([dt.datetime(2000, 1, 1, 8, 30), 0.5], pa.string(), ["2000-01-01 08:30:00", "0.5"]),
    ],
)  # fmt: skip
def test_types_that_change_between_chunks(
    cells: list[Any], expected_type: pa.DataType, expected: list[Any]
) -> None:
    # A second column keeps rows with a blank value from being skipped as blank rows.
    rows: list[list[Any]] = [["v", "k"], *([cell, i] for i, cell in enumerate(cells))]

    _, [array, _] = collect_columns(rows, LIMITS, chunk_cells=1)

    assert array.type == expected_type
    assert array.to_pylist() == expected


def test_a_column_first_seen_in_a_later_chunk_is_empty_before() -> None:
    rows: list[list[Any]] = [["a"], [1], [2], [3, "x"], [4]]

    header, [first, second] = collect_columns(rows, LIMITS, chunk_cells=2)

    assert header == ["a", None]
    assert first.to_pylist() == [1, 2, 3, 4]
    assert second.to_pylist() == [None, None, "x", None]


def test_the_row_limit_counts_rows_across_chunks() -> None:
    rows: list[list[Any]] = [["a"], *([i] for i in range(4))]

    with pytest.raises(DatasetLimitExceededError):
        collect_columns(rows, IngestionLimits(max_rows=3, max_columns=5), chunk_cells=1)
    _, [array] = collect_columns(rows, IngestionLimits(max_rows=4, max_columns=5), chunk_cells=1)
    assert array.to_pylist() == [0, 1, 2, 3]


def test_a_workbook_read_in_tiny_chunks_matches_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[list[object]] = [
        ["id", "amount", "mixed", "when"],
        [1, 10, 1, "2024-01-01"],
        [2, 10.5, "two", dt.datetime(2024, 1, 2, 9, 30)],
        [3, None, 3.5, dt.datetime(2024, 1, 3)],
    ]
    path = tmp_path / "upload.xlsx"
    path.write_bytes(xlsx_bytes(rows))
    whole = ingest(path, FileFormat.XLSX, LIMITS)

    monkeypatch.setattr(ingestion, "XLSX_CHUNK_CELLS", 1)
    chunked = ingest(path, FileFormat.XLSX, LIMITS)

    assert chunked.table.equals(whole.table)
    assert chunked.table.column("mixed").to_pylist() == ["1", "two", "3.5"]
    assert chunked.table.column("amount").to_pylist() == [10.0, 10.5, None]


def _numeric_rows(count: int, width: int) -> Iterator[list[Any]]:
    yield [f"c{i}" for i in range(width)]
    for row in range(count):
        yield [row * 0.5 + column for column in range(width)]


def _python_peak(function: Any, rows: Iterator[list[Any]], **kw: Any) -> int:
    tracemalloc.start()
    try:
        function(rows, IngestionLimits(max_rows=1_000_000, max_columns=50), **kw)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_python_objects_are_bounded_by_the_chunk_not_the_sheet() -> None:
    # tracemalloc sees Python objects (what used to grow with every cell), not Arrow's
    # buffers: the chunked reader's peak stays a small fraction of the one-pass reader's.
    one_pass = _python_peak(_reference_columns, _numeric_rows(60_000, 5))
    chunked = _python_peak(collect_columns, _numeric_rows(60_000, 5), chunk_cells=10_000)

    assert chunked * 5 < one_pass, (chunked, one_pass)
