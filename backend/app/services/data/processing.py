"""Upload processing: parse, copy to Parquet and profile (the steps that hold the data).

Runs in a separate, killable process (DATA_ISOLATION=process, app/core/isolation.py), so a
revoked upload slot stops it at once and the API process never holds a parsed table. It
reads the received file and writes the Parquet copy in the parent's temporary directory;
it has no network, database or storage access. The parent stores the files and writes the
dataset rows from the small report.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.data.formats import FileFormat
from app.services.data.ingestion import IngestedDataset, IngestionLimits, ingest, write_parquet
from app.services.data.profiling import profile_table

logger = logging.getLogger(__name__)

PROFILING_FAILED_MESSAGE = "Profiling failed. The dataset was stored and can be profiled again."


@dataclass(frozen=True)
class UploadTask:
    path: Path  # the received file
    file_format: FileFormat
    limits: IngestionLimits
    parquet_path: Path  # where the Parquet copy is written
    profile_sample_rows: int


@dataclass(frozen=True)
class UploadReport:
    parquet_size: int
    row_count: int
    column_count: int
    column_schema: list[dict[str, str]]
    profiling: dict[str, Any]  # the version's profiling_* and profile fields


def process_upload(task: UploadTask) -> UploadReport:
    ingested = ingest(task.path, task.file_format, task.limits)
    parquet_size = write_parquet(ingested.table, task.parquet_path)
    return UploadReport(
        parquet_size=parquet_size,
        row_count=ingested.row_count,
        column_count=ingested.column_count,
        column_schema=[
            {"name": c.name, "source_name": c.source_name, "dtype": c.dtype}
            for c in ingested.columns
        ],
        profiling=_profile(ingested, task.profile_sample_rows),
    )


def _profile(ingested: IngestedDataset, sample_rows: int) -> dict[str, Any]:
    try:
        profile = profile_table(ingested.table, sample_rows=sample_rows)
    except Exception as exc:
        # Type only: exception messages may quote cell values.
        logger.error("profiling_failed", extra={"error_type": type(exc).__name__})
        return {
            "profiling_status": "failed",
            "profile": None,
            "profiling_error": PROFILING_FAILED_MESSAGE,
            "profiled_at": None,
        }
    return {
        "profiling_status": "completed",
        "profile": profile.model_dump(mode="json"),
        "profiling_error": None,
        "profiled_at": datetime.now(UTC),
    }
