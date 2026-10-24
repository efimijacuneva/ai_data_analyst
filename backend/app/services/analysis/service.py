"""AnalysisEngine: owner-scoped, deterministic execution of an AnalysisPlan.

    resolve version (owner-scoped)  ->  compile against its stored schema
    ->  fetch its Parquet copy via ObjectStorage  ->  sandboxed DuckDB  ->  AnalysisResult

Usable without any LLM: agents call ``run`` with a plan they produced.
"""

import logging
import tempfile
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.admission import Admission, get_admission
from app.core.config import Settings
from app.core.isolation import (
    StepAnswerTooLargeError,
    StepDiedError,
    StepMemoryError,
    run_isolated,
)
from app.core.logging import bind_context
from app.db.repositories.datasets import DatasetRepository
from app.services.analysis.compiler import CompilerLimits, compile_plan
from app.services.analysis.errors import InvalidPlanError, PlanIssue, QueryResourceLimitError
from app.services.analysis.executor import ExecutionLimits, QueryTask, RawResult, run_query
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import (
    AnalysisResult,
    ExecutionInfo,
    QueryInfo,
    result_columns,
    result_rows,
    to_json_scalar,
)
from app.services.analysis.types import DatasetSchema
from app.services.data.versions import download_version_parquet, resolve_owned_version
from app.services.storage.base import ObjectStorage

logger = logging.getLogger(__name__)


def compiler_limits(settings: Settings) -> CompilerLimits:
    return CompilerLimits(
        max_result_rows=settings.analysis_max_result_rows,
        max_result_columns=settings.analysis_max_result_columns,
        max_plan_operations=settings.analysis_max_plan_operations,
    )


def execution_limits(settings: Settings) -> ExecutionLimits:
    return ExecutionLimits(
        timeout_seconds=settings.analysis_query_timeout_seconds,
        memory_limit_mb=settings.analysis_memory_limit_mb,
        threads=settings.analysis_threads,
    )


def validate_plan(
    plan: AnalysisPlan, column_schema: Iterable[Mapping[str, Any]], settings: Settings
) -> list[PlanIssue]:
    """Schema-aware validation only (no I/O, no execution), with the engine's own rules.

    Used by the agent layer's validator node. ``AnalysisEngine.run`` validates again
    independently: each boundary checks its own input.
    """
    try:
        compile_plan(
            plan, DatasetSchema.from_column_schema(column_schema), compiler_limits(settings)
        )
    except InvalidPlanError as exc:
        return list(exc.issues)
    return []


class AnalysisEngine:
    def __init__(
        self,
        session: Session,
        storage: ObjectStorage,
        settings: Settings,
        *,
        admission: Admission | None = None,
    ) -> None:
        self._datasets = DatasetRepository(session)
        self._storage = storage
        self._settings = settings
        self._admission = admission or get_admission(settings)

    def run(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        plan: AnalysisPlan,
        version_id: uuid.UUID | None = None,
    ) -> AnalysisResult:
        version = resolve_owned_version(self._datasets, owner_id, dataset_id, version_id)
        schema = DatasetSchema.from_column_schema(version.column_schema)
        query = compile_plan(plan, schema, compiler_limits(self._settings))

        # Compiled first: an invalid plan never takes a query slot.
        with (
            self._admission.hold("query"),
            bind_context(user_id=str(owner_id), dataset_id=str(dataset_id)),
            tempfile.TemporaryDirectory(prefix="ada-analysis-") as workdir,
        ):
            parquet_path = Path(workdir) / "data.parquet"
            download_version_parquet(self._storage, version, parquet_path)
            raw = self._run(QueryTask(parquet_path, query, execution_limits(self._settings)))

        logger.info(
            "analysis_executed",
            extra={
                # Shape only: no plan values, no SQL, no data.
                "dataset_id": str(dataset_id),
                "version_id": str(version.id),
                "mode": query.mode,
                "operations": plan.operation_count,
                "columns_loaded": len(query.source_columns),
                "row_count": raw.table.num_rows,
                "truncated": raw.truncated,
                "duration_ms": raw.duration_ms,
            },
        )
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
                dataset_id=dataset_id,
                version_id=version.id,
                version_number=version.version_number,
                mode=query.mode,
                duration_ms=raw.duration_ms,
            ),
        )

    def _run(self, task: QueryTask) -> RawResult:
        # Reading the columns and executing hold the data: in a child process that is
        # killed if the query slot is lost (DATA_ISOLATION=process).
        if self._settings.data_isolation == "inline":
            return run_query(task)
        limit = self._settings.query_max_memory_mb
        try:
            return run_isolated(run_query, task, memory_mb=limit or None)
        except (StepMemoryError, StepAnswerTooLargeError):
            raise QueryResourceLimitError() from None
        except StepDiedError:
            if not limit:
                raise
            # Under a memory limit, DuckDB or Arrow that cannot allocate aborts the child.
            raise QueryResourceLimitError() from None
