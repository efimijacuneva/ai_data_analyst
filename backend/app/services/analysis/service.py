"""AnalysisEngine: owner-scoped, deterministic execution of an AnalysisPlan.

    resolve version (owner-scoped)  ->  compile against its stored schema
    ->  fetch its Parquet copy via ObjectStorage  ->  sandboxed DuckDB  ->  AnalysisResult

Usable without any LLM: Phase 5 agents call ``run`` with a plan they produced.
"""

import logging
import tempfile
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import bind_context
from app.db.models.dataset import DatasetVersion
from app.db.repositories.datasets import DatasetRepository
from app.services.analysis.compiler import CompilerLimits, compile_plan
from app.services.analysis.errors import DatasetDataUnavailableError, InvalidPlanError, PlanIssue
from app.services.analysis.executor import ExecutionLimits, execute, load_table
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
from app.services.datasets import DatasetNotFoundError, DatasetVersionNotFoundError
from app.services.storage import keys
from app.services.storage.base import ObjectNotFoundError, ObjectStorage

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
    def __init__(self, session: Session, storage: ObjectStorage, settings: Settings) -> None:
        self._datasets = DatasetRepository(session)
        self._storage = storage
        self._settings = settings

    def run(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        plan: AnalysisPlan,
        version_id: uuid.UUID | None = None,
    ) -> AnalysisResult:
        version = self._resolve_version(owner_id, dataset_id, version_id)
        schema = DatasetSchema.from_column_schema(version.column_schema)
        query = compile_plan(plan, schema, compiler_limits(self._settings))

        with (
            bind_context(user_id=str(owner_id), dataset_id=str(dataset_id)),
            tempfile.TemporaryDirectory(prefix="ada-analysis-") as workdir,
        ):
            parquet_path = Path(workdir) / "data.parquet"
            self._download_parquet(version, parquet_path)
            table = load_table(parquet_path, query.source_columns)
            raw = execute(query, table, execution_limits(self._settings))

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
            columns=result_columns(raw.table.schema),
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

    def _resolve_version(
        self, owner_id: uuid.UUID, dataset_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> DatasetVersion:
        if version_id is not None:
            version = self._datasets.get_version_owned(dataset_id, version_id, owner_id)
            if version is None:
                raise DatasetVersionNotFoundError()
            return version
        latest = self._datasets.latest_versions_owned(owner_id, [dataset_id]).get(dataset_id)
        if latest is None:
            raise DatasetNotFoundError()
        return latest

    def _download_parquet(self, version: DatasetVersion, destination: Path) -> None:
        # Defence in depth: the key must sit under this exact version's prefix, even
        # though it comes from an immutable row the application wrote itself.
        expected_prefix = keys.dataset_version_prefix(version.dataset_id, version.id)
        if not version.parquet_object_key.startswith(expected_prefix):
            logger.error("unexpected_object_key", extra={"version_id": str(version.id)})
            raise DatasetDataUnavailableError()
        try:
            self._storage.download_file(version.parquet_object_key, destination)
        except ObjectNotFoundError as exc:
            logger.error("parquet_object_missing", extra={"version_id": str(version.id)})
            raise DatasetDataUnavailableError() from exc
