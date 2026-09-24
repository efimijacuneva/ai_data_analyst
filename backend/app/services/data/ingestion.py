"""Parse a verified upload into a normalised Arrow table and write it as Parquet.

Parsing is Arrow-native (pyarrow.csv for CSV, openpyxl read-only streaming for
XLSX): typed columns without a pandas round-trip, and memory bounded by the
upload size limit plus the row/column limits.
"""

import csv
import datetime as dt
import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq
from openpyxl import load_workbook

from app.services.data.errors import (
    DatasetLimitExceededError,
    EmptyDatasetError,
    MalformedDatasetError,
)
from app.services.data.formats import FileFormat

logger = logging.getLogger(__name__)

MAX_COLUMN_NAME_LENGTH = 128
SNIFF_BYTES = 64 * 1024
CSV_DELIMITERS = ",;\t|"
NULL_TOKENS = ["", "NA", "N/A", "n/a", "NULL", "null", "NaN", "nan", "None", "#N/A"]
_EXPECTED_COLUMNS = re.compile(r"Expected (\d+) columns, got (\d+)")
_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class IngestionLimits:
    max_rows: int
    max_columns: int


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    source_name: str
    dtype: str


@dataclass(frozen=True)
class IngestedDataset:
    table: Any  # pyarrow.Table (pyarrow ships no type hints)
    columns: list[ColumnInfo]

    @property
    def row_count(self) -> int:
        return int(self.table.num_rows)

    @property
    def column_count(self) -> int:
        return int(self.table.num_columns)


def ingest(path: Path, file_format: FileFormat, limits: IngestionLimits) -> IngestedDataset:
    table = read_csv(path) if file_format is FileFormat.CSV else read_xlsx(path, limits)
    return normalize_table(table, limits)


# --- CSV -----------------------------------------------------------------------


def detect_delimiter(path: Path) -> str:
    with path.open("rb") as handle:
        sample = handle.read(SNIFF_BYTES).decode("utf-8-sig", errors="ignore")
    try:
        return csv.Sniffer().sniff(sample, delimiters=CSV_DELIMITERS).delimiter
    except csv.Error:
        return ","


def read_csv(path: Path) -> Any:
    try:
        return pa_csv.read_csv(
            path,
            parse_options=pa_csv.ParseOptions(
                delimiter=detect_delimiter(path), newlines_in_values=True
            ),
            convert_options=pa_csv.ConvertOptions(
                null_values=NULL_TOKENS, strings_can_be_null=True
            ),
        )
    except pa.ArrowInvalid as exc:
        message = str(exc)
        if "Empty CSV file" in message:
            raise EmptyDatasetError("The file is empty.") from None
        # Arrow's messages quote the offending row; only numbers are passed on.
        if match := _EXPECTED_COLUMNS.search(message):
            raise MalformedDatasetError(
                f"A row has {match.group(2)} fields but the header defines {match.group(1)}."
            ) from None
        logger.info("csv_parse_failed", extra={"error_type": type(exc).__name__})
        raise MalformedDatasetError("The CSV file could not be parsed.") from None


# --- XLSX ----------------------------------------------------------------------


def read_xlsx(path: Path, limits: IngestionLimits) -> Any:
    """First worksheet; first non-empty row is the header; cached formula values only."""
    try:
        # read_only streams rows; data_only returns cached values (formulas are never
        # evaluated); openpyxl parses the XML with defusedxml (installed as a dependency).
        workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except Exception as exc:  # untrusted file: XML/zip/parser errors of any kind are a 422
        logger.info("xlsx_open_failed", extra={"error_type": type(exc).__name__})
        raise MalformedDatasetError("The .xlsx file could not be read.") from None
    try:
        if not workbook.worksheets:
            raise EmptyDatasetError("The workbook contains no worksheets.")
        header, rows = _collect_rows(workbook.worksheets[0].iter_rows(values_only=True), limits)
    except (EmptyDatasetError, DatasetLimitExceededError):
        raise
    except Exception as exc:  # untrusted file: any parser failure is a client error (422)
        logger.info("xlsx_parse_failed", extra={"error_type": type(exc).__name__})
        raise MalformedDatasetError("The .xlsx file could not be parsed.") from None
    finally:
        workbook.close()

    width = max([len(header), *(len(row) for row in rows)])
    header = [*header, *[None] * (width - len(header))]
    arrays = [
        _to_arrow_array([row[i] if i < len(row) else None for row in rows]) for i in range(width)
    ]
    return pa.Table.from_arrays(arrays, names=[_raw_name(value) for value in header])


def _collect_rows(
    rows: Iterable[Sequence[Any]], limits: IngestionLimits
) -> tuple[list[Any], list[list[Any]]]:
    header: list[Any] | None = None
    data: list[list[Any]] = []
    for raw in rows:
        row = _trim_trailing_empty(raw)
        if not row:
            continue  # blank rows (often just formatting) are skipped
        if len(row) > limits.max_columns:
            raise DatasetLimitExceededError(
                f"The dataset has more than {limits.max_columns} columns."
            )
        if header is None:
            header = row
            continue
        if len(data) >= limits.max_rows:
            raise DatasetLimitExceededError(f"The dataset has more than {limits.max_rows} rows.")
        data.append(row)
    if header is None or not data:
        raise EmptyDatasetError()
    return header, data


def _trim_trailing_empty(row: Sequence[Any]) -> list[Any]:
    values = list(row)
    while values and _is_blank(values[-1]):
        values.pop()
    return values


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _to_arrow_array(values: list[Any]) -> Any:
    values = [None if _is_blank(v) else v for v in values]
    if any(isinstance(v, dt.datetime) for v in values):
        # Arrow would coerce a date/datetime mix to date32 and silently drop the time.
        values = [dt.datetime.combine(v, dt.time()) if type(v) is dt.date else v for v in values]
    try:
        array = pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
        # Mixed types in one column (e.g. numbers and text): keep everything as text.
        array = pa.array([None if v is None else str(v) for v in values], type=pa.string())
    return array


def _raw_name(value: Any) -> str:
    return "" if value is None else str(value)


# --- Normalisation / Parquet ---------------------------------------------------


def normalize_column_names(raw_names: Sequence[str]) -> list[str]:
    """Trimmed, printable, unique (case-insensitively), non-empty column names."""
    names: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_names, start=1):
        # Whitespace (incl. tabs/newlines inside quoted headers) collapses to one space
        # first; any remaining control/format characters are then dropped.
        name = _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", raw))
        name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
        name = name.strip()[:MAX_COLUMN_NAME_LENGTH] or f"column_{index}"
        candidate, suffix = name, 2
        while candidate.lower() in seen:
            candidate = f"{name[: MAX_COLUMN_NAME_LENGTH - 4]}_{suffix}"
            suffix += 1
        seen.add(candidate.lower())
        names.append(candidate)
    return names


def normalize_table(table: Any, limits: IngestionLimits) -> IngestedDataset:
    if table.num_columns == 0 or table.num_rows == 0:
        raise EmptyDatasetError()
    if table.num_columns > limits.max_columns:
        raise DatasetLimitExceededError(f"The dataset has more than {limits.max_columns} columns.")
    if table.num_rows > limits.max_rows:
        raise DatasetLimitExceededError(f"The dataset has more than {limits.max_rows} rows.")

    source_names = [str(name) for name in table.column_names]
    names = normalize_column_names(source_names)
    columns = []
    for column in table.columns:
        # All-empty columns have Arrow type "null"; store them as text for downstream tools.
        columns.append(column.cast(pa.string()) if pa.types.is_null(column.type) else column)
    normalized = pa.Table.from_arrays(columns, names=names)
    infos = [
        ColumnInfo(name=name, source_name=source[:256], dtype=str(field.type))
        for name, source, field in zip(names, source_names, normalized.schema, strict=True)
    ]
    return IngestedDataset(table=normalized, columns=infos)


def write_parquet(table: Any, path: Path) -> int:
    pq.write_table(table, path, compression="zstd")
    return path.stat().st_size
