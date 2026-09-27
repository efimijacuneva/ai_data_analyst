"""Logical column types and the dataset schema the compiler validates against.

The schema comes from the immutable ``dataset_versions.column_schema`` written in
ingestion (normalised column names + Arrow type strings), never from the plan.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class LogicalType(StrEnum):
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    STRING = "string"
    DATE = "date"
    TIMESTAMP = "timestamp"
    OTHER = "other"


NUMERIC = frozenset({LogicalType.INTEGER, LogicalType.FLOAT})
TEMPORAL = frozenset({LogicalType.DATE, LogicalType.TIMESTAMP})
ORDERABLE = NUMERIC | TEMPORAL | {LogicalType.STRING}
COMPARABLE = ORDERABLE | {LogicalType.BOOLEAN}

_INTEGER = re.compile(r"u?int(8|16|32|64)")
_DECIMAL = re.compile(r"decimal(?:128|256)?\((\d+), *(-?\d+)\)")


def logical_type_from_arrow(dtype: str) -> LogicalType:
    """Map an Arrow type string (as stored in column_schema) to a logical type."""
    if _INTEGER.fullmatch(dtype):
        return LogicalType.INTEGER
    if dtype in {"float", "double", "halffloat", "float16", "float32", "float64"}:
        return LogicalType.FLOAT
    if match := _DECIMAL.fullmatch(dtype):
        # DuckDB returns SUM(BIGINT) as HUGEINT, which Arrow represents as decimal(38, 0).
        return LogicalType.INTEGER if int(match.group(2)) == 0 else LogicalType.FLOAT
    if dtype == "bool":
        return LogicalType.BOOLEAN
    if dtype in {"string", "large_string", "utf8", "large_utf8"}:
        return LogicalType.STRING
    if dtype.startswith(("date32", "date64")):
        return LogicalType.DATE
    if dtype.startswith("timestamp["):
        return LogicalType.TIMESTAMP
    return LogicalType.OTHER


@dataclass(frozen=True)
class SchemaColumn:
    name: str
    dtype: str
    logical_type: LogicalType


class DatasetSchema:
    """Ordered, case-insensitively unique column set of one dataset version."""

    def __init__(self, columns: Iterable[SchemaColumn]) -> None:
        self.columns: tuple[SchemaColumn, ...] = tuple(columns)
        self._by_name = {column.name: column for column in self.columns}

    @classmethod
    def from_column_schema(cls, column_schema: Iterable[Mapping[str, Any]]) -> "DatasetSchema":
        return cls(
            SchemaColumn(
                name=str(item["name"]),
                dtype=str(item["dtype"]),
                logical_type=logical_type_from_arrow(str(item["dtype"])),
            )
            for item in column_schema
        )

    def get(self, name: str) -> SchemaColumn | None:
        # Exact match only: references never "fuzzy-resolve" to another column.
        return self._by_name.get(name)

    @property
    def names(self) -> list[str]:
        return [column.name for column in self.columns]
