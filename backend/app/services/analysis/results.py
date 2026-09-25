"""Structured, JSON-safe analysis results (no DuckDB or Arrow objects escape)."""

import datetime as dt
import math
import uuid
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.services.analysis.types import LogicalType, logical_type_from_arrow

JsonScalar = str | int | float | bool | None


class ResultColumn(BaseModel):
    name: str
    type: LogicalType = Field(description="Logical type: integer, float, string, date, ...")


class QueryInfo(BaseModel):
    """The exact query the engine ran, for auditability (values are bound parameters)."""

    sql: str
    parameters: dict[str, JsonScalar]


class ExecutionInfo(BaseModel):
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    mode: str
    duration_ms: float


class AnalysisResult(BaseModel):
    columns: list[ResultColumn]
    rows: list[list[JsonScalar]] = Field(description="Row-major values, in `columns` order.")
    row_count: int
    truncated: bool = Field(
        description="True when the plan's explicit `limit` cut off further rows (top-N)."
    )
    row_limit: int
    query: QueryInfo
    execution: ExecutionInfo


def to_json_scalar(value: Any) -> JsonScalar:
    """Convert a value from Arrow/DuckDB into a strict-JSON-compatible scalar."""
    if value is None or isinstance(value, bool | str | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None  # NaN/Infinity are not JSON
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    return str(value)


def result_columns(arrow_schema: Any) -> list[ResultColumn]:
    return [
        ResultColumn(name=field.name, type=logical_type_from_arrow(str(field.type)))
        for field in arrow_schema
    ]


def result_rows(arrow_table: Any) -> list[list[JsonScalar]]:
    columns = [
        [to_json_scalar(value) for value in column.to_pylist()] for column in arrow_table.columns
    ]
    return [list(row) for row in zip(*columns, strict=True)] if columns else []
