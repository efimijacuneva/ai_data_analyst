"""Object-key conventions. Keys are built only from server-generated UUIDs and enums.

    datasets/{dataset_id}/versions/{version_id}/original/source.{csv|xlsx}
    datasets/{dataset_id}/versions/{version_id}/data.parquet
    datasets/{dataset_id}/jobs/{job_id}/request.json     (the question of a background job)
    datasets/{dataset_id}/jobs/{job_id}/result.json      (its stored workflow outcome)

Job documents live under their dataset, so deleting a dataset removes them too.
"""

import uuid

from app.services.data.formats import FileFormat
from app.services.storage.base import validate_object_key


def dataset_prefix(dataset_id: uuid.UUID) -> str:
    return validate_object_key(f"datasets/{dataset_id}/", prefix=True)


def dataset_version_prefix(dataset_id: uuid.UUID, version_id: uuid.UUID) -> str:
    return validate_object_key(f"datasets/{dataset_id}/versions/{version_id}/", prefix=True)


def original_upload_key(
    dataset_id: uuid.UUID, version_id: uuid.UUID, file_format: FileFormat
) -> str:
    prefix = dataset_version_prefix(dataset_id, version_id)
    return validate_object_key(f"{prefix}original/source.{file_format.value}")


def parquet_key(dataset_id: uuid.UUID, version_id: uuid.UUID) -> str:
    return validate_object_key(f"{dataset_version_prefix(dataset_id, version_id)}data.parquet")


def job_prefix(dataset_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return validate_object_key(f"{dataset_prefix(dataset_id)}jobs/{job_id}/", prefix=True)


def job_request_key(dataset_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return validate_object_key(f"{job_prefix(dataset_id, job_id)}request.json")


def job_result_key(dataset_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return validate_object_key(f"{job_prefix(dataset_id, job_id)}result.json")
