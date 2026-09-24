"""S3 implementation of ObjectStorage, used for both AWS S3 and local SeaweedFS.

Differences between the two are configuration only: a custom endpoint (with
path-style addressing) and static keys locally; the default endpoint and the
IAM role's credentials on AWS.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings
from app.services.storage.base import (
    ObjectNotFoundError,
    StorageUnavailableError,
    validate_object_key,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

logger = logging.getLogger(__name__)

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}
_DELETE_BATCH = 1000  # S3 DeleteObjects limit


class S3ObjectStorage:
    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings, *, bucket: str | None = None) -> "S3ObjectStorage":
        custom_endpoint = settings.s3_endpoint_url is not None
        config = Config(
            region_name=settings.aws_region,
            signature_version="s3v4",
            connect_timeout=settings.s3_connect_timeout_seconds,
            read_timeout=settings.s3_read_timeout_seconds,
            retries={"mode": "standard", "max_attempts": settings.s3_max_attempts},
            s3={"addressing_style": "path" if custom_endpoint else "auto"},
        )
        kwargs: dict[str, Any] = {"config": config, "endpoint_url": settings.s3_endpoint_url}
        if settings.aws_access_key_id and settings.aws_secret_access_key:
            kwargs["aws_access_key_id"] = settings.aws_access_key_id.get_secret_value()
            kwargs["aws_secret_access_key"] = settings.aws_secret_access_key.get_secret_value()
        # Creating a client performs no network I/O.
        client: S3Client = boto3.client("s3", **kwargs)
        return cls(client, bucket or settings.aws_s3_bucket)

    def put_file(self, key: str, path: Path, *, content_type: str) -> None:
        validate_object_key(key)
        try:
            # upload_file switches to multipart automatically for large files.
            self._client.upload_file(
                str(path), self.bucket, key, ExtraArgs={"ContentType": content_type}
            )
        except (BotoCoreError, ClientError) as exc:
            self._raise_unavailable("put", exc)

    def download_file(self, key: str, path: Path) -> None:
        validate_object_key(key)
        try:
            self._client.download_file(self.bucket, key, str(path))
        except ClientError as exc:
            if _error_code(exc) in _NOT_FOUND_CODES:
                raise ObjectNotFoundError(key) from exc
            self._raise_unavailable("download", exc)
        except BotoCoreError as exc:
            self._raise_unavailable("download", exc)

    def exists(self, key: str) -> bool:
        validate_object_key(key)
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in _NOT_FOUND_CODES:
                return False
            self._raise_unavailable("head", exc)
        except BotoCoreError as exc:
            self._raise_unavailable("head", exc)
        return True

    def delete(self, key: str) -> None:
        validate_object_key(key)
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
        except (BotoCoreError, ClientError) as exc:
            self._raise_unavailable("delete", exc)

    def delete_prefix(self, prefix: str) -> int:
        validate_object_key(prefix, prefix=True)
        if not prefix.endswith("/"):
            # "datasets/abc" would also match "datasets/abcdef/...".
            raise ValueError("delete_prefix requires a prefix ending with '/'")
        deleted = 0
        try:
            paginator = self._client.get_paginator("list_objects_v2")
            keys = [
                obj["Key"]
                for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix)
                for obj in page.get("Contents", [])
            ]
            for start in range(0, len(keys), _DELETE_BATCH):
                batch = keys[start : start + _DELETE_BATCH]
                response = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
                )
                if response.get("Errors"):
                    raise StorageUnavailableError("Some objects could not be deleted.")
                deleted += len(batch)
        except (BotoCoreError, ClientError) as exc:
            self._raise_unavailable("delete_prefix", exc)
        return deleted

    def check(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except (BotoCoreError, ClientError) as exc:
            self._raise_unavailable("head_bucket", exc)

    def ensure_bucket(self) -> bool:
        """Create the bucket if missing (local emulator only). Returns True if created."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return False
        except ClientError as exc:
            if _error_code(exc) not in _NOT_FOUND_CODES | {"NoSuchBucket"}:
                raise
        self._client.create_bucket(Bucket=self.bucket)
        return True

    def _raise_unavailable(self, operation: str, exc: Exception) -> NoReturn:
        # Log the error class/code only: messages can include request details.
        logger.error(
            "storage_error",
            extra={
                "operation": operation,
                "error_type": type(exc).__name__,
                "error_code": _error_code(exc) if isinstance(exc, ClientError) else None,
            },
        )
        raise StorageUnavailableError() from exc


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))
