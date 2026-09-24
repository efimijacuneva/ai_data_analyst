"""Dataset API contracts and the stored profile structure.

Object keys are deliberately absent from every response: storage layout is an
internal detail and clients never address storage directly.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SemanticType = Literal["numeric", "categorical", "text", "datetime", "boolean", "id", "other"]
ProfilingStatus = Literal["pending", "completed", "failed"]


# --- Profile (stored as JSONB, returned as-is) ------------------------------------


class NumericStats(BaseModel):
    min: float | None
    max: float | None
    mean: float | None
    median: float | None
    std: float | None
    q25: float | None
    q75: float | None


class DatetimeStats(BaseModel):
    min: str | None
    max: str | None
    detected_format: str | None = Field(
        default=None, description="For text columns that look like dates, the format seen."
    )


class ValueCount(BaseModel):
    value: str
    count: int


class ColumnProfile(BaseModel):
    name: str
    dtype: str
    semantic_type: SemanticType
    missing_count: int
    missing_pct: float
    unique_count: int
    unique_pct: float
    is_likely_id: bool
    is_potential_target: bool
    target_reason: str | None = None
    numeric: NumericStats | None = None
    datetime: DatetimeStats | None = None
    top_values: list[ValueCount] | None = None
    sample_values: list[str]


class DatasetProfile(BaseModel):
    row_count: int
    column_count: int
    sampled: bool = Field(
        description="True when distribution statistics were computed on a random sample."
    )
    sample_size: int
    duplicate_row_count: int | None
    memory_bytes: int
    columns: list[ColumnProfile]
    likely_id_columns: list[str]
    likely_datetime_columns: list[str]
    potential_target_columns: list[str]
    warnings: list[str]


# --- API ------------------------------------------------------------------------


class SchemaColumn(BaseModel):
    name: str = Field(description="Normalised column name used by the platform.")
    source_name: str = Field(description="Header as it appeared in the uploaded file.")
    dtype: str


class DatasetVersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version_number: int
    original_filename: str
    file_format: Literal["csv", "xlsx"]
    size_bytes: int
    row_count: int
    column_count: int
    profiling_status: ProfilingStatus
    created_at: datetime


class DatasetVersionDetail(DatasetVersionSummary):
    sha256: str
    content_type: str
    parquet_size_bytes: int
    columns: list[SchemaColumn]
    profile: DatasetProfile | None
    profiling_error: str | None
    profiled_at: datetime | None


class DatasetRead(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    created_at: datetime
    updated_at: datetime
    version_count: int
    latest_version: DatasetVersionSummary | None


class DatasetDetail(DatasetRead):
    versions: list[DatasetVersionSummary] = Field(description="Newest first.")
    latest_version_detail: DatasetVersionDetail | None


class DatasetList(BaseModel):
    items: list[DatasetRead]
    total: int
    limit: int
    offset: int


class DatasetUploadResponse(BaseModel):
    dataset: DatasetRead
    version: DatasetVersionDetail
