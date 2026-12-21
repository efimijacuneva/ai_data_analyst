"""Parsing and normalisation of CSV/XLSX into Arrow tables and Parquet."""

import datetime as dt
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services.data.errors import (
    DatasetLimitExceededError,
    EmptyDatasetError,
    MalformedDatasetError,
)
from app.services.data.formats import FileFormat
from app.services.data.ingestion import (
    IngestedDataset,
    IngestionLimits,
    _to_arrow_array,
    ingest,
    normalize_column_names,
    write_parquet,
)
from tests.factories import SALES_CSV, xlsx_bytes

LIMITS = IngestionLimits(max_rows=1000, max_columns=50)


def _csv(tmp_path: Path, text: str | bytes) -> Path:
    path = tmp_path / "upload.csv"
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return path


def _xlsx(
    tmp_path: Path, rows: list[list[object]], extra_sheet_rows: list[list[object]] | None = None
) -> Path:
    path = tmp_path / "upload.xlsx"
    path.write_bytes(xlsx_bytes(rows, extra_sheet_rows=extra_sheet_rows))
    return path


def _types(result: IngestedDataset) -> dict[str, str]:
    return {c.name: c.dtype for c in result.columns}


# --- CSV -----------------------------------------------------------------------------


def test_csv_types_are_inferred(tmp_path: Path) -> None:
    result = ingest(_csv(tmp_path, SALES_CSV), FileFormat.CSV, LIMITS)

    assert result.row_count == 5
    assert result.column_count == 7
    assert _types(result) == {
        "order_id": "int64",
        "order_date": "date32[day]",
        "region": "string",
        "category": "string",
        "quantity": "int64",
        "unit_price": "double",
        "revenue": "double",
    }


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_csv_delimiter_is_detected(tmp_path: Path, delimiter: str) -> None:
    text = f"a{delimiter}b{delimiter}c\n1{delimiter}2{delimiter}3\n4{delimiter}5{delimiter}6\n"

    result = ingest(_csv(tmp_path, text), FileFormat.CSV, LIMITS)

    assert [c.name for c in result.columns] == ["a", "b", "c"]
    assert result.table.column("c").to_pylist() == [3, 6]


def test_csv_with_bom_quoted_newlines_and_null_tokens(tmp_path: Path) -> None:
    text = '﻿name,note,score\nAna,"line one\nline two",NA\nBo,"has, comma",7\n'

    result = ingest(_csv(tmp_path, text), FileFormat.CSV, LIMITS)

    assert result.columns[0].name == "name"  # BOM not part of the header
    assert result.table.column("note").to_pylist() == ["line one\nline two", "has, comma"]
    assert result.table.column("score").to_pylist() == [None, 7]


def test_csv_type_falls_back_to_text_when_a_late_value_does_not_fit(tmp_path: Path) -> None:
    text = "code\n" + "1\n" * 5000 + "A-17\n"

    result = ingest(_csv(tmp_path, text), FileFormat.CSV, IngestionLimits(10_000, 10))

    assert _types(result) == {"code": "string"}


def test_csv_missing_values_become_nulls(tmp_path: Path) -> None:
    result = ingest(_csv(tmp_path, "a,b\n1,\n,x\n3,y\n"), FileFormat.CSV, LIMITS)

    assert result.table.column("a").to_pylist() == [1, None, 3]
    assert result.table.column("b").to_pylist() == [None, "x", "y"]


def test_csv_ragged_row_is_malformed_without_echoing_data(tmp_path: Path) -> None:
    with pytest.raises(MalformedDatasetError) as exc_info:
        ingest(_csv(tmp_path, "a,b\n1,2\nsecret-value,4,5\n"), FileFormat.CSV, LIMITS)

    assert "3 fields" in exc_info.value.message
    assert "secret-value" not in exc_info.value.message


def test_csv_header_only_is_empty(tmp_path: Path) -> None:
    with pytest.raises(EmptyDatasetError):
        ingest(_csv(tmp_path, "a,b,c\n"), FileFormat.CSV, LIMITS)


def test_csv_row_limit(tmp_path: Path) -> None:
    text = "a\n" + "1\n" * 11

    with pytest.raises(DatasetLimitExceededError, match="10 rows"):
        ingest(_csv(tmp_path, text), FileFormat.CSV, IngestionLimits(max_rows=10, max_columns=5))


def test_csv_column_limit(tmp_path: Path) -> None:
    header = ",".join(f"c{i}" for i in range(6))

    with pytest.raises(DatasetLimitExceededError, match="5 columns"):
        ingest(
            _csv(tmp_path, f"{header}\n{','.join('1' * 6)}\n"),
            FileFormat.CSV,
            IngestionLimits(max_rows=10, max_columns=5),
        )


def test_all_empty_column_is_stored_as_text(tmp_path: Path) -> None:
    result = ingest(_csv(tmp_path, "a,empty\n1,\n2,\n"), FileFormat.CSV, LIMITS)

    assert _types(result)["empty"] == "string"


# --- column names --------------------------------------------------------------------


def test_column_names_are_normalised_and_unique() -> None:
    raw = ["  Revenue ", "revenue", "", "Revenue", "a\tb\nc", "x" * 200, "\x00ctrl"]

    names = normalize_column_names(raw)

    assert names[:5] == ["Revenue", "revenue_2", "column_3", "Revenue_3", "a b c"]
    assert len(names[5]) == 128
    assert names[6] == "ctrl"
    assert len({n.lower() for n in names}) == len(names)


def test_source_names_are_kept_for_reference(tmp_path: Path) -> None:
    result = ingest(_csv(tmp_path, "x,x\n1,2\n"), FileFormat.CSV, LIMITS)

    assert [(c.name, c.source_name) for c in result.columns] == [("x", "x"), ("x_2", "x")]


# --- XLSX ------------------------------------------------------------------------------


def test_xlsx_cell_types_are_preserved(tmp_path: Path) -> None:
    rows: list[list[object]] = [
        ["id", "when", "amount", "active", "label"],
        [1, dt.datetime(2024, 1, 5, 10, 30), 10.5, True, "a"],
        [2, dt.datetime(2024, 2, 1, 8, 0), 20.0, False, "b"],
    ]

    result = ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, LIMITS)

    assert _types(result) == {
        "id": "int64",
        "when": "timestamp[us]",
        "amount": "double",
        "active": "bool",
        "label": "string",
    }


def test_mixed_date_and_datetime_values_keep_the_time() -> None:
    # Plain Arrow inference would pick date32 here and silently drop 15:45.
    array = _to_arrow_array([dt.date(2024, 1, 1), dt.datetime(2024, 1, 2, 15, 45), None])

    assert pa.types.is_timestamp(array.type)
    assert array.to_pylist() == [
        dt.datetime(2024, 1, 1, 0, 0),
        dt.datetime(2024, 1, 2, 15, 45),
        None,
    ]


D1, D2 = dt.date(2024, 1, 1), dt.date(2024, 3, 5)
T1 = dt.datetime(2024, 1, 2, 15, 45)


@pytest.mark.parametrize(
    ("cells", "expected_type", "expected"),
    [
        # One kind of cell: its type.
        ([1, 2, None], pa.int64(), [1, 2, None]),
        ([1.5, 2.25], pa.float64(), [1.5, 2.25]),
        ([True, False, None], pa.bool_(), [True, False, None]),
        (["a", " b ", None], pa.string(), ["a", " b ", None]),
        ([D1, D2], pa.date32(), [D1, D2]),
        ([T1, None], pa.timestamp("us"), [T1, None]),
        ([dt.time(9, 30), dt.time(17)], pa.time64("us"), [dt.time(9, 30), dt.time(17)]),
        ([dt.timedelta(hours=1)], pa.duration("us"), [dt.timedelta(hours=1)]),
        ([None, "", "  "], pa.null(), [None, None, None]),
        # Combinations that lose nothing.
        ([1, 2.5, None], pa.float64(), [1.0, 2.5, None]),
        ([D1, T1], pa.timestamp("us"), [dt.datetime(2024, 1, 1), T1]),
        # Anything else is exact text: never a number read as a date, a flag as a number.
        ([D1, 0], pa.string(), ["2024-01-01", "0"]),
        ([D1, 45000.5], pa.string(), ["2024-01-01", "45000.5"]),
        ([T1, 0], pa.string(), ["2024-01-02 15:45:00", "0"]),
        ([dt.time(9, 30), T1], pa.string(), ["09:30:00", "2024-01-02 15:45:00"]),
        ([dt.timedelta(hours=1), 3], pa.string(), ["1:00:00", "3"]),
        ([True, 1, 0.5], pa.string(), ["True", "1", "0.5"]),
        ([D1, T1, "n/a"], pa.string(), ["2024-01-01", "2024-01-02 15:45:00", "n/a"]),
        ([0, "#DIV/0!", None], pa.string(), ["0", "#DIV/0!", None]),
        ([2**70, 1], pa.string(), [str(2**70), "1"]),
        ([2**60, 1.5], pa.string(), [str(2**60), "1.5"]),
        ([Decimal("1.50")], pa.string(), ["1.50"]),
    ],
)  # fmt: skip
def test_column_types_lose_no_value(
    cells: list[object], expected_type: pa.DataType, expected: list[object]
) -> None:
    array = _to_arrow_array(cells)

    assert array.type == expected_type
    assert array.to_pylist() == expected


def test_xlsx_numbers_in_a_date_column_are_kept_as_written(tmp_path: Path) -> None:
    rows: list[list[object]] = [
        ["when", "amount", "flag", "note", "formula", "id"],
        [T1, 10, True, "first", "=1+1", 1],
        [0, 10.5, False, None, "=A2*2", 2],
        [None, None, None, "third", None, 3],
        [dt.datetime(2024, 2, 1), 7, True, "fourth", None, 4],
    ]

    result = ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, LIMITS)

    assert _types(result) == {
        "when": "string",  # a 0 among dates: the column is text, the 0 is not 1970-01-01
        "amount": "double",
        "flag": "bool",
        "note": "string",
        "formula": "string",  # formulas without a cached value are missing, never evaluated
        "id": "int64",
    }
    assert result.table.column("when").to_pylist() == [
        "2024-01-02 15:45:00", "0", None, "2024-02-01 00:00:00",
    ]  # fmt: skip
    assert result.table.column("amount").to_pylist() == [10.0, 10.5, None, 7.0]
    assert result.table.column("formula").to_pylist() == [None, None, None, None]


def test_xlsx_mixed_type_column_becomes_text(tmp_path: Path) -> None:
    rows: list[list[object]] = [["value", "n"], [1, 1], ["two", 2], [3.5, 3], [None, 4]]

    result = ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, LIMITS)

    assert _types(result) == {"value": "string", "n": "int64"}
    assert result.table.column("value").to_pylist() == ["1", "two", "3.5", None]


def test_xlsx_skips_blank_rows_and_uses_first_sheet_only(tmp_path: Path) -> None:
    rows: list[list[object]] = [[None, None], ["a", "b"], [1, 2], [None, None], [3, 4]]

    result = ingest(
        _xlsx(tmp_path, rows, extra_sheet_rows=[["other"], ["ignored"]]), FileFormat.XLSX, LIMITS
    )

    assert [c.name for c in result.columns] == ["a", "b"]
    assert result.table.column("a").to_pylist() == [1, 3]


def test_xlsx_data_wider_than_header_gets_generated_names(tmp_path: Path) -> None:
    rows: list[list[object]] = [["a"], [1, "extra"]]

    result = ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, LIMITS)

    assert [c.name for c in result.columns] == ["a", "column_2"]


def test_xlsx_formulas_are_never_evaluated(tmp_path: Path) -> None:
    # openpyxl-written files have no cached results: the formula must not run, so the
    # value is simply missing (Excel-saved files carry the cached value instead).
    rows: list[list[object]] = [["a", "b"], [1, "=1+1"], [2, "=A3*10"]]

    result = ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, LIMITS)

    assert result.table.column("b").to_pylist() == [None, None]


def test_xlsx_with_header_only_is_empty(tmp_path: Path) -> None:
    with pytest.raises(EmptyDatasetError):
        ingest(_xlsx(tmp_path, [["a", "b"]]), FileFormat.XLSX, LIMITS)


def test_xlsx_row_limit_is_enforced_while_streaming(tmp_path: Path) -> None:
    values: list[object] = list(range(20))
    rows: list[list[object]] = [["a"], *([v] for v in values)]

    with pytest.raises(DatasetLimitExceededError):
        ingest(_xlsx(tmp_path, rows), FileFormat.XLSX, IngestionLimits(max_rows=10, max_columns=5))


def test_xlsx_with_broken_workbook_xml_is_malformed(tmp_path: Path) -> None:
    from tests.factories import zip_bytes

    path = tmp_path / "upload.xlsx"
    path.write_bytes(
        zip_bytes({"[Content_Types].xml": b"<Types", "xl/workbook.xml": b"<not-closed"})
    )

    with pytest.raises(MalformedDatasetError):
        ingest(path, FileFormat.XLSX, LIMITS)


def test_xlsx_xml_entity_expansion_is_blocked(tmp_path: Path) -> None:
    """openpyxl parses through defusedxml, so a 'billion laughs' payload is refused."""
    import openpyxl.xml

    assert openpyxl.xml.DEFUSEDXML is True
    import zipfile

    original = xlsx_bytes([["a"], [1]])
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"&lol2;</workbook>"
    )
    source = tmp_path / "original.xlsx"
    source.write_bytes(original)
    target = tmp_path / "upload.xlsx"
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w") as dst:
        for item in src.infolist():
            data = bomb if item.filename == "xl/workbook.xml" else src.read(item.filename)
            dst.writestr(item, data)

    with pytest.raises(MalformedDatasetError):
        ingest(target, FileFormat.XLSX, LIMITS)


# --- Parquet -----------------------------------------------------------------------------


def test_parquet_roundtrip_preserves_schema_and_rows(tmp_path: Path) -> None:
    result = ingest(_csv(tmp_path, SALES_CSV), FileFormat.CSV, LIMITS)

    size = write_parquet(result.table, tmp_path / "data.parquet")
    back = pq.read_table(tmp_path / "data.parquet")

    assert size > 0
    assert back.schema.equals(result.table.schema)
    assert back.equals(result.table)
    assert back.column("revenue").to_pylist() == [21.0, 59.99, 31.5, 20.0, 119.98]
    assert isinstance(back, pa.Table)


def test_running_out_of_memory_while_parsing_a_workbook_is_not_called_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under the upload child's memory limit, a MemoryError must reach the isolation layer (the
    # limit error), not become "the file could not be parsed".
    from app.services.data import ingestion

    def no_memory(*_: object, **__: object) -> None:
        raise MemoryError

    path = _xlsx(tmp_path, [["a"], [1]])
    monkeypatch.setattr(ingestion, "collect_columns", no_memory)
    with pytest.raises(MemoryError):
        ingest(path, FileFormat.XLSX, LIMITS)
    monkeypatch.setattr(ingestion, "load_workbook", no_memory)
    with pytest.raises(MemoryError):
        ingest(path, FileFormat.XLSX, LIMITS)
