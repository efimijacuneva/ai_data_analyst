"""Owner-scoped access to a dataset version's stored data, shared by the engines.

The analytical engine (Phase 4) and the ML engine (Phase 7) read data the same way:
resolve the version through an owner-scoped query, then download that version's
Parquet copy, whose key must sit under the version's own prefix.
"""

import logging
import uuid
from pathlib import Path

from app.db.models.dataset import DatasetVersion
from app.db.repositories.datasets import DatasetRepository
from app.services.analysis.errors import DatasetDataUnavailableError
from app.services.datasets import DatasetNotFoundError, DatasetVersionNotFoundError
from app.services.storage import keys
from app.services.storage.base import ObjectNotFoundError, ObjectStorage

logger = logging.getLogger(__name__)


def resolve_owned_version(
    datasets: DatasetRepository,
    owner_id: uuid.UUID,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID | None,
) -> DatasetVersion:
    """The requested version, or the latest; 404 for missing and foreign alike."""
    if version_id is not None:
        version = datasets.get_version_owned(dataset_id, version_id, owner_id)
        if version is None:
            raise DatasetVersionNotFoundError()
        return version
    latest = datasets.latest_versions_owned(owner_id, [dataset_id]).get(dataset_id)
    if latest is None:
        raise DatasetNotFoundError()
    return latest


def download_version_parquet(
    storage: ObjectStorage, version: DatasetVersion, destination: Path
) -> None:
    # Defence in depth: the key must sit under this exact version's prefix, even
    # though it comes from an immutable row the application wrote itself.
    expected_prefix = keys.dataset_version_prefix(version.dataset_id, version.id)
    if not version.parquet_object_key.startswith(expected_prefix):
        logger.error("unexpected_object_key", extra={"version_id": str(version.id)})
        raise DatasetDataUnavailableError()
    try:
        storage.download_file(version.parquet_object_key, destination)
    except ObjectNotFoundError as exc:
        logger.error("parquet_object_missing", extra={"version_id": str(version.id)})
        raise DatasetDataUnavailableError() from exc
