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
# Spreadsheet cells held as Python objects at once while reading; then they become Arrow.
XLSX_CHUNK_CELLS = 100_000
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
    except MemoryError:
        raise  # out of memory (a child's limit) is not the file's fault
    except Exception as exc:  # untrusted file: XML/zip/parser errors of any kind are a 422
        logger.info("xlsx_open_failed", extra={"error_type": type(exc).__name__})
        raise MalformedDatasetError("The .xlsx file could not be read.") from None
    try:
        if not workbook.worksheets:
            raise EmptyDatasetError("The workbook contains no worksheets.")
        header, arrays = collect_columns(workbook.worksheets[0].iter_rows(values_only=True), limits)
    except (EmptyDatasetError, DatasetLimitExceededError, MemoryError):
        raise
    except Exception as exc:  # untrusted file: any parser failure is a client error (422)
        logger.info("xlsx_parse_failed", extra={"error_type": type(exc).__name__})
        raise MalformedDatasetError("The .xlsx file could not be parsed.") from None
    finally:
        workbook.close()

    return pa.Table.from_arrays(arrays, names=[_raw_name(value) for value in header])


def collect_columns(
    rows: Iterable[Sequence[Any]], limits: IngestionLimits, chunk_cells: int | None = None
) -> tuple[list[Any], list[Any]]:
    """The header (padded to the widest row) and one Arrow array per column.

    Cells are held as Python objects only until ``chunk_cells`` (default XLSX_CHUNK_CELLS)
    of them are buffered; each column's chunk then becomes an Arrow array. The result is
    the one ``_to_arrow_array`` gives for each whole column; memory grows with the compact
    Arrow data, not with one Python object per cell.
    """
    chunk_cells = chunk_cells or XLSX_CHUNK_CELLS
    header: list[Any] | None = None
    columns: list[_ColumnBuilder] = []
    flushed = buffered = 0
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
            columns = [_ColumnBuilder(0, 0) for _ in header]
            continue
        if flushed + buffered >= limits.max_rows:
            raise DatasetLimitExceededError(f"The dataset has more than {limits.max_rows} rows.")
        # A row wider than any before adds columns, empty in the rows already read.
        columns.extend(_ColumnBuilder(flushed, buffered) for _ in range(len(row) - len(columns)))
        for index, column in enumerate(columns):
            column.buffer.append(row[index] if index < len(row) else None)
        buffered += 1
        if buffered * len(columns) >= chunk_cells:
            for column in columns:
                column.flush()
            flushed, buffered = flushed + buffered, 0
    if header is None or flushed + buffered == 0:
        raise EmptyDatasetError()
    header = [*header, *[None] * (len(columns) - len(header))]
    return header, [column.finish() for column in columns]


class _ColumnBuilder:
    """One column, chunk by chunk.

    A piece is ``(array, ints)`` for a chunk Arrow could type (``ints`` marks the whole
    numbers of a float chunk, else None), or the raw values of a chunk it could not.
    """

    def __init__(self, flushed: int, buffered: int) -> None:
        self.pieces: list[Any] = [(pa.nulls(flushed), None)] if flushed else []
        self.buffer: list[Any] = [None] * buffered

    def flush(self) -> None:
        if self.buffer:
            self.pieces.append(_chunk_piece(self.buffer))
            self.buffer = []

    def finish(self) -> Any:
        self.flush()
        arrays = [piece[0] for piece in self.pieces if isinstance(piece, tuple)]
        types = {array.type for array in arrays if not pa.types.is_null(array.type)}
        if len(arrays) == len(self.pieces) and len(types) <= 1:
            target = types.pop() if types else pa.null()
            return pa.concat_arrays(
                [a if a.type == target else pa.nulls(len(a), target) for a in arrays]
            )
        # The chunks disagree (e.g. numbers, then text; dates, then datetimes): decide on the
        # whole column, exactly as a single pass would. Only this column is expanded.
        values: list[Any] = []
        for piece in self.pieces:
            values.extend(_piece_values(piece))
        return _to_arrow_array(values)


def _chunk_piece(values: list[Any]) -> Any:
    values = [None if _is_blank(v) else v for v in values]
    # A chunk becomes Arrow early only when its values come back exactly: one known cell
    # type, or whole numbers with decimals (openpyxl reads 1 as int and 2.5 as float). Any
    # other mix keeps its values until the whole column is decided (_to_arrow_array).
    types = {type(v) for v in values if v is not None}
    if (len(types) > 1 and types != {int, float}) or any(t not in _CELL_KINDS for t in types):
        return values
    try:
        array = pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
        return values  # e.g. an integer beyond int64: the column will be text
    # Doubles hold 1 as 1.0: remember which were integers, so a column that turns out to be
    # text keeps "1", not "1.0".
    ints = pa.array([type(v) is int for v in values]) if types == {int, float} else None
    return array, ints


def _piece_values(piece: Any) -> list[Any]:
    if not isinstance(piece, tuple):
        return list(piece)
    array, ints = piece
    values: list[Any] = array.to_pylist()
    if ints is None:
        return values
    # Exact: Arrow only stores integers up to 2**53 as doubles and refuses larger ones.
    return [int(v) if is_int else v for v, is_int in zip(values, ints.to_pylist(), strict=True)]


def _trim_trailing_empty(row: Sequence[Any]) -> list[Any]:
    values = list(row)
    while values and _is_blank(values[-1]):
        values.pop()
    return values


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# What a spreadsheet cell can hold, by the Python type openpyxl returns for it.
_CELL_KINDS: dict[type, str] = {
    bool: "boolean",
    int: "number",
    float: "number",
    str: "text",
    dt.datetime: "datetime",
    dt.date: "date",
    dt.time: "time",
    dt.timedelta: "duration",
}


def _to_arrow_array(values: list[Any]) -> Any:
    """One spreadsheet column: typed when its cells agree, otherwise exact text.

    A column keeps a type only when combining its cells loses nothing: whole numbers with
    decimals become decimals (Arrow refuses integers a double cannot hold exactly), and
    dates with datetimes become datetimes at midnight. Every other mix becomes text, each
    cell written as it was: left to itself Arrow would turn 0 next to a date into
    1970-01-01 and drop the time of a datetime next to a date.
    """
    values = [None if _is_blank(v) else v for v in values]
    kinds = {_CELL_KINDS.get(type(v), "other") for v in values if v is not None}
    if kinds == {"date", "datetime"}:
        values = [dt.datetime.combine(v, dt.time()) if type(v) is dt.date else v for v in values]
    elif len(kinds) > 1 or "other" in kinds:
        return _as_text(values)
    try:
        return pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
        return _as_text(values)  # an integer beyond int64, or one a double cannot hold


def _as_text(values: list[Any]) -> Any:
    return pa.array([None if v is None else str(v) for v in values], type=pa.string())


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
