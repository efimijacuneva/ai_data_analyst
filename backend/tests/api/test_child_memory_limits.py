"""Optional memory limits for the upload and query child processes (off by default).

A configured limit is applied in the child, and going over it fails the operation with the
usual limit error, stores nothing, and leaves no child process behind.
"""

import multiprocessing
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.database import Database
from app.main import create_app
from app.services.storage.s3 import S3ObjectStorage
from tests import isolation_targets as targets
from tests.factories import DATASETS, register_and_login, upload

COUNT_PLAN = {"aggregations": [{"function": "count", "alias": "rows"}]}


def _csv(rows: int = 150_000) -> bytes:
    """About 4 MB: parsing it needs far more than 1 MiB on top of the child's start."""
    lines = ["id,amount,region"] + [f"{i},{i * 1.5},region-{i % 50}" for i in range(rows)]
    return ("\n".join(lines) + "\n").encode()


@contextmanager
def _client(
    settings: Settings, database: Database, storage: S3ObjectStorage
) -> Iterator[TestClient]:
    with TestClient(create_app(settings, database, storage)) as client:
        yield client


def test_an_upload_over_its_memory_limit_fails_and_stores_nothing(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    limited = db_settings.model_copy(update={"upload_max_memory_mb": 1})

    with _client(limited, database, storage) as client:
        owner = register_and_login(client, "upload-memory@example.com")
        response = upload(client, owner, _csv())
        listed = client.get(DATASETS, headers=owner).json()

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "DATASET_LIMIT_EXCEEDED"
    assert "UPLOAD_MAX_MEMORY_MB" in response.json()["error"]["message"]
    assert listed["total"] == 0
    assert multiprocessing.active_children() == []


def test_without_a_limit_the_same_upload_succeeds(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    assert db_settings.upload_max_memory_mb == 0  # the default: no limit until measured

    with _client(db_settings, database, storage) as client:
        owner = register_and_login(client, "upload-no-limit@example.com")
        response = upload(client, owner, _csv())

    assert response.status_code == 201, response.text


def test_an_upload_fits_a_limit_the_size_of_the_allocators_first_reservation(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    # pyarrow's mimalloc reserves 1 GiB at a time. Committed at once (its default where the
    # kernel overcommits), that reservation fills a limit of 1025 MiB (on the AWS host already
    # 1024): the child aborted and a 15-row file was "over the limit". The image has it commit
    # on use (MIMALLOC_ARENA_EAGER_COMMIT=0, backend/Dockerfile).
    limited = db_settings.model_copy(update={"upload_max_memory_mb": 1025})

    with _client(limited, database, storage) as client:
        owner = register_and_login(client, "upload-arena@example.com")
        response = upload(client, owner, _csv(15))

    assert response.status_code == 201, response.text


def test_a_query_over_its_memory_limit_fails_cleanly(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    limited = db_settings.model_copy(update={"query_max_memory_mb": 1})
    with _client(db_settings, database, storage) as client:
        owner = register_and_login(client, "query-memory@example.com")
        dataset = upload(client, owner, _csv()).json()["dataset"]["id"]
        unlimited = client.post(
            f"{DATASETS}/{dataset}/query", headers=owner, json={"plan": COUNT_PLAN}
        )

    with _client(limited, database, storage) as client:
        response = client.post(
            f"{DATASETS}/{dataset}/query", headers=owner, json={"plan": COUNT_PLAN}
        )

    assert unlimited.status_code == 200, unlimited.text
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "QUERY_RESOURCE_LIMIT"
    assert multiprocessing.active_children() == []


def test_a_child_that_dies_under_an_upload_limit_is_the_limit_error(
    db_settings: Settings, database: Database, storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    # Native code that cannot allocate under the limit aborts the process instead of raising.
    from app.services import datasets

    monkeypatch.setattr(datasets, "process_upload", targets.crash)
    limited = db_settings.model_copy(update={"upload_max_memory_mb": 512})

    with _client(limited, database, storage) as client:
        owner = register_and_login(client, "upload-died@example.com")
        response = upload(client, owner, _csv(10))
        listed = client.get(DATASETS, headers=owner).json()

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "DATASET_LIMIT_EXCEEDED"
    assert listed["total"] == 0
    assert multiprocessing.active_children() == []


def test_without_a_limit_a_dead_upload_child_stays_an_internal_error(
    db_settings: Settings, database: Database, storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services import datasets

    monkeypatch.setattr(datasets, "process_upload", targets.crash)

    with _client(db_settings, database, storage) as client:
        owner = register_and_login(client, "upload-died-unlimited@example.com")
        with TestClient(client.app, raise_server_exceptions=False) as quiet:
            response = upload(quiet, owner, _csv(10))

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


def test_a_child_that_dies_under_a_query_limit_is_the_limit_error(
    db_settings: Settings, database: Database, storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.analysis import service

    with _client(db_settings, database, storage) as client:
        owner = register_and_login(client, "query-died@example.com")
        dataset = upload(client, owner, _csv(10)).json()["dataset"]["id"]
    monkeypatch.setattr(service, "run_query", targets.crash)
    limited = db_settings.model_copy(update={"query_max_memory_mb": 256})

    with _client(limited, database, storage) as client:
        response = client.post(
            f"{DATASETS}/{dataset}/query", headers=owner, json={"plan": COUNT_PLAN}
        )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "QUERY_RESOURCE_LIMIT"
    assert multiprocessing.active_children() == []
