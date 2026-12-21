"""Failure handling: a failed upload never leaves a row pointing at missing data,
and compensation removes objects that were already written."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.main import create_app
from app.services.storage.base import StorageUnavailableError
from app.services.storage.s3 import S3ObjectStorage
from tests.conftest import make_settings
from tests.factories import SALES_CSV, register_and_login, upload

pytestmark = pytest.mark.integration


class FailingParquetStorage:
    """Real storage, except writes of the Parquet copy fail (after the original succeeded)."""

    def __init__(self, inner: S3ObjectStorage) -> None:
        self.inner = inner
        self.written: list[str] = []

    def put_file(self, key: str, path: Path, *, content_type: str) -> None:
        if key.endswith("data.parquet"):
            raise StorageUnavailableError()
        self.inner.put_file(key, path, content_type=content_type)
        self.written.append(key)

    def download_file(self, key: str, path: Path) -> None:
        self.inner.download_file(key, path)

    def exists(self, key: str) -> bool:
        return self.inner.exists(key)

    def delete(self, key: str) -> None:
        self.inner.delete(key)

    def delete_prefix(self, prefix: str) -> int:
        return self.inner.delete_prefix(prefix)

    def check(self) -> None:
        self.inner.check()


def _row_counts(database: Database) -> tuple[int, int]:
    with database.session() as session:
        return (
            len(session.scalars(select(Dataset)).all()),
            len(session.scalars(select(DatasetVersion)).all()),
        )


def test_storage_outage_returns_503_and_writes_nothing(
    migrated_database_url: str, database: Database
) -> None:
    # Real database, unreachable object storage.
    app = create_app(make_settings(database_url=migrated_database_url), database)
    with TestClient(app) as client:
        headers = register_and_login(client, "a@example.com")
        response = upload(client, headers, SALES_CSV.encode())

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "STORAGE_UNAVAILABLE"
    assert _row_counts(database) == (0, 0)


def test_partial_storage_write_is_rolled_back(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    failing = FailingParquetStorage(storage)
    with TestClient(create_app(db_settings, database, failing)) as client:
        headers = register_and_login(client, "a@example.com")
        response = upload(client, headers, SALES_CSV.encode())

    assert response.status_code == 503
    assert len(failing.written) == 1  # the original was stored first...
    assert not storage.exists(failing.written[0])  # ...and removed by compensation
    assert _row_counts(database) == (0, 0)


def test_database_failure_after_upload_removes_stored_objects(
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.db.repositories.datasets import DatasetRepository

    written: list[str] = []
    original_put = storage.put_file

    def tracking_put(key: str, path: Path, *, content_type: str) -> None:
        original_put(key, path, content_type=content_type)
        written.append(key)

    def failing_add_version(self: DatasetRepository, version: DatasetVersion) -> None:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(storage, "put_file", tracking_put)
    monkeypatch.setattr(DatasetRepository, "add_version", failing_add_version)
    with TestClient(create_app(db_settings, database, storage)) as client:
        headers = register_and_login(client, "a@example.com")
        response = upload(client, headers, SALES_CSV.encode())

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert len(written) == 2  # original + parquet were written...
    assert not any(storage.exists(key) for key in written)  # ...then cleaned up
    assert _row_counts(database) == (0, 0)  # and the dataset row was rolled back


def test_profiling_failure_still_stores_the_dataset(
    db_settings: Settings, database: Database, storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    def broken_profiler(*args: object, **kwargs: object) -> None:
        raise RuntimeError("secret-cell-value broke the profiler")

    # Profiling runs in the upload's child process; inline here, so the broken one is used.
    monkeypatch.setattr("app.services.data.processing.profile_table", broken_profiler)
    inline = db_settings.model_copy(update={"data_isolation": "inline"})
    with TestClient(create_app(inline, database, storage)) as api_client:
        headers = register_and_login(api_client, "a@example.com")
        response = upload(api_client, headers, SALES_CSV.encode())

    assert response.status_code == 201
    version = response.json()["version"]
    assert version["profiling_status"] == "failed"
    assert version["profile"] is None
    assert "can be profiled again" in version["profiling_error"]
    # The failure is logged by type only: the message could contain data values.
    assert "secret-cell-value" not in caplog.text
    assert "secret-cell-value" not in response.text
