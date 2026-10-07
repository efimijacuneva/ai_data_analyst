"""The evaluation dataset behind the workflow's real tool protocols, without a database.

The CSV goes through the application's own ingestion and profiling, and every plan through
the application's own compiler and sandboxed DuckDB executor: exactly the code that answers
real questions. Only persistence (PostgreSQL rows, S3 objects, ownership lookups) is left
out, because it is not what the evaluation measures (the test suite covers it).
"""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.agents.models import DatasetContext
from app.agents.tools import AnalysisExecutionInput, DatasetContextInput, build_dataset_context
from app.core.config import Settings
from app.schemas.datasets import DatasetVersionDetail, SchemaColumn
from app.services.analysis.compiler import compile_plan
from app.services.analysis.errors import PlanIssue
from app.services.analysis.executor import execute
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import (
    AnalysisResult,
    ExecutionInfo,
    QueryInfo,
    result_columns,
    result_rows,
    to_json_scalar,
)
from app.services.analysis.service import compiler_limits, execution_limits, validate_plan
from app.services.analysis.types import DatasetSchema
from app.services.data.formats import FileFormat
from app.services.data.ingestion import IngestionLimits, ingest
from app.services.data.profiling import profile_table

DATASET_ID = uuid.UUID("e7a1e7a1-0000-4000-8000-000000000001")
VERSION_ID = uuid.UUID("e7a1e7a1-0000-4000-8000-000000000002")
EVAL_USER = uuid.UUID("e7a1e7a1-0000-4000-8000-000000000003")
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class LocalDataset:
    def __init__(self, path: Path, settings: Settings) -> None:
        self.path = path
        self._settings = settings
        ingested = ingest(
            path,
            FileFormat.CSV,
            IngestionLimits(
                max_rows=settings.dataset_max_rows, max_columns=settings.dataset_max_columns
            ),
        )
        profile = profile_table(ingested.table, sample_rows=settings.profile_sample_rows)
        version = DatasetVersionDetail(
            id=VERSION_ID,
            version_number=1,
            original_filename=path.name,
            file_format="csv",
            size_bytes=path.stat().st_size,
            row_count=ingested.row_count,
            column_count=ingested.column_count,
            profiling_status="completed",
            created_at=_EPOCH,
            sha256="0" * 64,
            content_type="text/csv",
            parquet_size_bytes=0,
            columns=[
                SchemaColumn(name=c.name, source_name=c.source_name, dtype=c.dtype)
                for c in ingested.columns
            ],
            profile=profile,
            profiling_error=None,
            profiled_at=_EPOCH,
        )
        self.context: DatasetContext = build_dataset_context(DATASET_ID, path.stem, version)
        self.table: Any = ingested.table
        self.schema = DatasetSchema.from_column_schema(self.context.column_schema())

    # --- the workflow's tool protocols -------------------------------------------------------

    def context_tool(self, request: DatasetContextInput) -> DatasetContext:
        return self.context

    def execution_tool(self, request: AnalysisExecutionInput) -> AnalysisResult:
        query = compile_plan(request.plan, self.schema, compiler_limits(self._settings))
        table = self.table.select(list(query.source_columns))
        raw = execute(query, table, execution_limits(self._settings))
        return AnalysisResult(
            columns=result_columns(raw.table.schema, query.output_units),
            rows=result_rows(raw.table),
            row_count=raw.table.num_rows,
            truncated=raw.truncated,
            row_limit=query.row_limit,
            query=QueryInfo(
                sql=query.sql,
                parameters={k: to_json_scalar(v) for k, v in query.parameters.items()},
            ),
            execution=ExecutionInfo(
                dataset_id=DATASET_ID,
                version_id=VERSION_ID,
                version_number=1,
                mode=query.mode,
                duration_ms=raw.duration_ms,
            ),
        )

    def validate(self, plan: AnalysisPlan, column_schema: list[dict[str, str]]) -> list[PlanIssue]:
        return validate_plan(plan, column_schema, self._settings)
