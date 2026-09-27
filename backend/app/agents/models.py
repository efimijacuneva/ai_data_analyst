"""Value types shared across the agent layer (context, validation, errors, provenance).

Kept separate from ``state.py`` so visualization/report modules can use them without
importing the state (one-way dependencies: models <- visualization/report <- state).
"""

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_CONTEXT_COLUMNS = 500  # = the ingestion column limit; context is bounded per column
MAX_TOP_VALUES = 5
MAX_CONTEXT_VALUE_LENGTH = 50

ErrorKind = Literal[
    "request",
    "not_found",
    "provider",  # LLM provider unavailable or misconfigured
    "planning",
    "validation",
    "execution",
    "visualization",
    "report",  # the narrative fell back to fact-only text (never fatal)
    "interrupted",  # stopped from outside between two nodes (job cancelled or timed out)
    "internal",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- dataset context (what planners may know about the data) --------------------------


class ColumnContext(_Frozen):
    name: str
    dtype: str
    logical_type: str
    semantic_type: str | None = None
    missing_pct: float | None = None
    unique_count: int | None = None
    is_likely_id: bool = False
    is_potential_target: bool = False
    # The only cell-derived content: a few frequent values so a planner can write filters
    # such as region = "North". Bounded in count and length (see ADR-024).
    top_values: list[Annotated[str, Field(max_length=MAX_CONTEXT_VALUE_LENGTH)]] = Field(
        default_factory=list, max_length=MAX_TOP_VALUES
    )
    min: float | str | None = None
    max: float | str | None = None


class DatasetContext(_Frozen):
    dataset_id: uuid.UUID
    dataset_name: str
    version_id: uuid.UUID
    version_number: int
    row_count: int
    column_count: int
    columns: list[ColumnContext] = Field(max_length=MAX_CONTEXT_COLUMNS)
    profile_available: bool
    profile_sampled: bool = False
    likely_id_columns: list[str] = Field(default_factory=list)
    likely_datetime_columns: list[str] = Field(default_factory=list)
    potential_target_columns: list[str] = Field(default_factory=list)

    def column_schema(self) -> list[dict[str, str]]:
        """Name + Arrow type of every column: what schema-aware validation needs."""
        return [{"name": c.name, "dtype": c.dtype} for c in self.columns]


# --- validation, errors, provenance --------------------------------------------------------


class PlanIssueModel(_Frozen):
    path: str
    code: str
    message: str


class ValidationResult(_Frozen):
    valid: bool
    issues: list[PlanIssueModel] = Field(default_factory=list)
    attempt: int


class WorkflowError(_Frozen):
    kind: ErrorKind
    code: str  # stable, e.g. DATASET_NOT_FOUND, INVALID_ANALYSIS_PLAN, QUERY_TIMEOUT
    message: str  # safe for clients: never contains data values or internals
    node: str
    fatal: bool = True
    http_status: int = 500  # how an API should surface it (from the original AppError)
    details: list[PlanIssueModel] = Field(default_factory=list)


class StepRecord(_Frozen):
    node: str
    status: Literal["ok", "error"]
    duration_ms: float
