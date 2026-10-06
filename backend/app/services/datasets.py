"""Dataset use cases: upload (new dataset or new version), list, inspect, delete.

Upload ordering, chosen so failures never leave a row pointing at missing data:
  1. validate + parse + profile locally (no side effects yet)
  2. write both objects to storage under a fresh version-id prefix
  3. lock the dataset row, assign the version number, insert, commit
  4. if step 3 fails, delete the objects written in step 2 (compensation)
Deletion runs the other way round (rows first, then objects), so the worst case
in either direction is an orphaned object, never a dangling reference.
"""

import logging
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.logging import bind_context
from app.db.models.dataset import Dataset, DatasetVersion
from app.db.repositories.datasets import DatasetRepository
from app.schemas.datasets import (
    DatasetDetail,
    DatasetList,
    DatasetRead,
    DatasetUploadResponse,
    DatasetVersionDetail,
    DatasetVersionSummary,
)
from app.services.data.ingestion import IngestedDataset, IngestionLimits, ingest, write_parquet
from app.services.data.profiling import profile_table
from app.services.data.uploads import receive_upload
from app.services.storage import keys
from app.services.storage.base import ObjectStorage, StorageUnavailableError

logger = logging.getLogger(__name__)

PARQUET_CONTENT_TYPE = "application/vnd.apache.parquet"
DEFAULT_DATASET_NAME = "Untitled dataset"
PROFILING_FAILED_MESSAGE = "Profiling failed. The dataset was stored and can be profiled again."


class DatasetNotFoundError(NotFoundError):
    code = "DATASET_NOT_FOUND"
    message = "Dataset not found."


class DatasetVersionNotFoundError(NotFoundError):
    code = "DATASET_VERSION_NOT_FOUND"
    message = "Dataset version not found."


class DatasetQuotaReachedError(ConflictError):
    code = "DATASET_QUOTA_REACHED"
    message = "You have reached the maximum number of datasets. Delete one to upload another."


class DatasetVersionQuotaReachedError(ConflictError):
    code = "DATASET_VERSION_QUOTA_REACHED"
    message = "This dataset has reached the maximum number of versions."


class DatasetService:
    def __init__(self, session: Session, storage: ObjectStorage, settings: Settings) -> None:
        self._session = session
        self._storage = storage
        self._settings = settings
        self._datasets = DatasetRepository(session)

    # --- upload ---------------------------------------------------------------

    def upload(
        self,
        *,
        owner_id: uuid.UUID,
        source: BinaryIO,
        filename: str | None,
        content_type: str | None,
        name: str | None = None,
        description: str | None = None,
        dataset_id: uuid.UUID | None = None,
    ) -> DatasetUploadResponse:
        name = (name or "").strip() or None
        description = (description or "").strip() or None
        if dataset_id is not None:
            if name or description:
                raise BadRequestError(
                    "Name and description can only be set when creating a dataset."
                )
            # Fail fast (before reading the file) if the target is missing or not owned.
            dataset = self._datasets.get_owned(dataset_id, owner_id)
            if dataset is None:
                raise DatasetNotFoundError()
            max_versions = self._settings.dataset_max_versions
            if max_versions and self._datasets.next_version_number(dataset) > max_versions:
                raise DatasetVersionQuotaReachedError(details={"max_versions": max_versions})
        else:
            max_datasets = self._settings.dataset_max_per_user
            if max_datasets and self._datasets.count_owned(owner_id) >= max_datasets:
                raise DatasetQuotaReachedError(details={"max_datasets": max_datasets})

        target_dataset_id = dataset_id or uuid.uuid4()
        version_id = uuid.uuid4()
        with (
            bind_context(user_id=str(owner_id), dataset_id=str(target_dataset_id)),
            tempfile.TemporaryDirectory(prefix="ada-upload-") as workdir,
        ):
            received = receive_upload(
                source,
                filename=filename,
                declared_content_type=content_type,
                workdir=Path(workdir),
                max_bytes=self._settings.max_upload_bytes,
            )
            ingested = ingest(
                received.path,
                received.file_format,
                IngestionLimits(
                    max_rows=self._settings.dataset_max_rows,
                    max_columns=self._settings.dataset_max_columns,
                ),
            )
            parquet_path = Path(workdir) / "data.parquet"
            parquet_size = write_parquet(ingested.table, parquet_path)
            profiling = self._profile(ingested)

            original_key = keys.original_upload_key(
                target_dataset_id, version_id, received.file_format
            )
            parquet_key = keys.parquet_key(target_dataset_id, version_id)
            version_prefix = keys.dataset_version_prefix(target_dataset_id, version_id)

            self._storage.put_file(original_key, received.path, content_type=received.content_type)
            try:
                self._storage.put_file(parquet_key, parquet_path, content_type=PARQUET_CONTENT_TYPE)
                dataset, version = self._persist(
                    owner_id=owner_id,
                    dataset_id=dataset_id,
                    new_dataset_id=target_dataset_id,
                    version=DatasetVersion(
                        id=version_id,
                        original_filename=received.display_name,
                        file_format=received.file_format.value,
                        content_type=received.content_type,
                        size_bytes=received.size_bytes,
                        sha256=received.sha256,
                        original_object_key=original_key,
                        parquet_object_key=parquet_key,
                        parquet_size_bytes=parquet_size,
                        row_count=ingested.row_count,
                        column_count=ingested.column_count,
                        column_schema=[
                            {"name": c.name, "source_name": c.source_name, "dtype": c.dtype}
                            for c in ingested.columns
                        ],
                        **profiling,
                    ),
                    name=name or _default_name(received.display_name),
                    description=description,
                )
            except BaseException:
                self._session.rollback()
                self._remove_objects(version_prefix)
                raise

        logger.info(
            "dataset_version_created",
            extra={
                "user_id": str(owner_id),
                "dataset_id": str(dataset.id),
                "version_number": version.version_number,
                "rows": version.row_count,
                "columns": version.column_count,
                "size_bytes": version.size_bytes,
                "profiling_status": version.profiling_status,
            },
        )
        counts = self._datasets.version_counts_owned(owner_id, [dataset.id])
        return DatasetUploadResponse(
            dataset=_dataset_read(dataset, version, counts.get(dataset.id, 1)),
            version=DatasetVersionDetail.model_validate(version),
        )

    def _persist(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID | None,
        new_dataset_id: uuid.UUID,
        version: DatasetVersion,
        name: str,
        description: str | None,
    ) -> tuple[Dataset, DatasetVersion]:
        if dataset_id is None:
            dataset = Dataset(
                id=new_dataset_id, owner_id=owner_id, name=name[:200], description=description
            )
            self._datasets.add(dataset)
            version.version_number = 1
        else:
            locked = self._datasets.get_owned(dataset_id, owner_id, for_update=True)
            if locked is None:  # deleted while the file was being processed
                raise DatasetNotFoundError()
            dataset = locked
            version.version_number = self._datasets.next_version_number(dataset)
            dataset.updated_at = func.now()
        version.dataset_id = dataset.id
        self._datasets.add_version(version)
        self._session.commit()
        self._session.refresh(dataset)
        return dataset, version

    def _profile(self, ingested: IngestedDataset) -> dict[str, Any]:
        try:
            profile = profile_table(ingested.table, sample_rows=self._settings.profile_sample_rows)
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

    def _remove_objects(self, prefix: str) -> None:
        try:
            self._storage.delete_prefix(prefix)
        except StorageUnavailableError:
            logger.warning("orphaned_objects", extra={"prefix": prefix})

    # --- queries ----------------------------------------------------------------

    def list(self, owner_id: uuid.UUID, *, limit: int, offset: int) -> DatasetList:
        datasets = self._datasets.list_owned(owner_id, limit=limit, offset=offset)
        ids = [dataset.id for dataset in datasets]
        latest = self._datasets.latest_versions_owned(owner_id, ids)
        counts = self._datasets.version_counts_owned(owner_id, ids)
        return DatasetList(
            items=[_dataset_read(d, latest.get(d.id), counts.get(d.id, 0)) for d in datasets],
            total=self._datasets.count_owned(owner_id),
            limit=limit,
            offset=offset,
        )

    def get(self, owner_id: uuid.UUID, dataset_id: uuid.UUID) -> DatasetDetail:
        dataset = self._datasets.get_owned(dataset_id, owner_id)
        if dataset is None:
            raise DatasetNotFoundError()
        versions = self._datasets.list_versions_owned(dataset_id, owner_id)
        latest = versions[0] if versions else None
        summary = _dataset_read(dataset, latest, len(versions))
        return DatasetDetail(
            **summary.model_dump(),
            versions=[DatasetVersionSummary.model_validate(v) for v in versions],
            latest_version_detail=DatasetVersionDetail.model_validate(latest) if latest else None,
        )

    def get_version(
        self, owner_id: uuid.UUID, dataset_id: uuid.UUID, version_id: uuid.UUID
    ) -> DatasetVersionDetail:
        version = self._datasets.get_version_owned(dataset_id, version_id, owner_id)
        if version is None:
            raise DatasetVersionNotFoundError()
        return DatasetVersionDetail.model_validate(version)

    # --- delete -------------------------------------------------------------------

    def delete(self, owner_id: uuid.UUID, dataset_id: uuid.UUID) -> None:
        dataset = self._datasets.get_owned(dataset_id, owner_id, for_update=True)
        if dataset is None:
            raise DatasetNotFoundError()
        self._datasets.delete(dataset)  # versions cascade (ON DELETE CASCADE)
        self._session.commit()
        self._remove_objects(keys.dataset_prefix(dataset_id))
        logger.info(
            "dataset_deleted", extra={"user_id": str(owner_id), "dataset_id": str(dataset_id)}
        )


def _default_name(display_name: str) -> str:
    return PurePosixPath(display_name).stem.strip()[:200] or DEFAULT_DATASET_NAME


def _dataset_read(
    dataset: Dataset, latest: DatasetVersion | None, version_count: int
) -> DatasetRead:
    return DatasetRead(
        id=dataset.id,
        name=dataset.name,
        description=dataset.description,
        created_at=dataset.created_at,
        updated_at=dataset.updated_at,
        version_count=version_count,
        latest_version=DatasetVersionSummary.model_validate(latest) if latest else None,
    )
