"""Dataset upload and management over HTTP, against real Postgres and S3."""

import hashlib
import uuid
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.main import create_app
from app.services.storage.s3 import S3ObjectStorage
from tests.factories import (
    CSV_TYPE,
    DATASETS,
    SALES_CSV,
    XLSX_TYPE,
    register_and_login,
    upload,
    xlsx_bytes,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def alice(api_client: TestClient) -> dict[str, str]:
    return register_and_login(api_client, "alice@example.com")


def _versions(database: Database) -> list[DatasetVersion]:
    with database.session() as session:
        return list(session.scalars(select(DatasetVersion)).all())


# --- successful uploads -----------------------------------------------------------------


def test_csv_upload_creates_dataset_version_and_profile(
    api_client: TestClient, alice: dict[str, str]
) -> None:
    response = upload(api_client, alice, SALES_CSV.encode(), data={"description": "Q1 sales"})

    assert response.status_code == 201, response.text
    body = response.json()
    dataset, version = body["dataset"], body["version"]
    assert dataset["name"] == "sales"  # default: sanitised file stem
    assert dataset["description"] == "Q1 sales"
    assert dataset["version_count"] == 1
    assert version["version_number"] == 1
    assert version["original_filename"] == "sales.csv"
    assert (version["file_format"], version["content_type"]) == ("csv", "text/csv")
    assert (version["row_count"], version["column_count"]) == (5, 7)
    assert version["sha256"] == hashlib.sha256(SALES_CSV.encode()).hexdigest()
    assert version["profiling_status"] == "completed"
    assert version["profile"]["row_count"] == 5
    assert version["profile"]["likely_id_columns"] == ["order_id"]
    assert version["profile"]["likely_datetime_columns"] == ["order_date"]
    assert {c["name"] for c in version["columns"]} >= {"region", "revenue"}
    # Storage layout is internal: no object keys in the API.
    assert "object_key" not in response.text


def test_original_and_parquet_are_stored_separately_and_faithfully(
    api_client: TestClient,
    alice: dict[str, str],
    database: Database,
    storage: S3ObjectStorage,
    tmp_path: Path,
) -> None:
    upload(api_client, alice, SALES_CSV.encode())
    [version] = _versions(database)

    assert version.original_object_key != version.parquet_object_key
    storage.download_file(version.original_object_key, tmp_path / "original")
    storage.download_file(version.parquet_object_key, tmp_path / "data.parquet")

    # The original is byte-for-byte what was uploaded...
    assert (tmp_path / "original").read_bytes() == SALES_CSV.encode()
    # ...and the Parquet copy holds the same data, typed.
    table = pq.read_table(tmp_path / "data.parquet")
    assert table.num_rows == 5
    assert table.column("revenue").to_pylist() == [21.0, 59.99, 31.5, 20.0, 119.98]


def test_object_keys_are_server_generated_regardless_of_filename(
    api_client: TestClient, alice: dict[str, str], database: Database
) -> None:
    response = upload(api_client, alice, SALES_CSV.encode(), filename="../../../etc/evil.csv")

    assert response.status_code == 201
    assert response.json()["version"]["original_filename"] == "evil.csv"
    [version] = _versions(database)
    prefix = f"datasets/{version.dataset_id}/versions/{version.id}/"
    assert version.original_object_key == prefix + "original/source.csv"
    assert version.parquet_object_key == prefix + "data.parquet"
    assert "evil" not in version.original_object_key
    assert ".." not in version.original_object_key


def test_xlsx_upload(api_client: TestClient, alice: dict[str, str]) -> None:
    content = xlsx_bytes([["customer", "spend"], ["a", 10], ["b", 20.5]])

    response = upload(api_client, alice, content, filename="spend.xlsx", content_type=XLSX_TYPE)

    assert response.status_code == 201, response.text
    version = response.json()["version"]
    assert version["file_format"] == "xlsx"
    assert [c["dtype"] for c in version["columns"]] == ["string", "double"]


def test_new_version_keeps_previous_versions_intact(
    api_client: TestClient, alice: dict[str, str], database: Database, storage: S3ObjectStorage
) -> None:
    first = upload(api_client, alice, SALES_CSV.encode()).json()
    dataset_id = first["dataset"]["id"]
    updated_csv = SALES_CSV + "6,2024-03-30,West,Toys,1,4.0,4.0\n"

    second = upload(api_client, alice, updated_csv.encode(), data={"dataset_id": dataset_id})

    assert second.status_code == 201, second.text
    assert second.json()["version"]["version_number"] == 2
    assert second.json()["dataset"]["version_count"] == 2
    v1, v2 = sorted(_versions(database), key=lambda v: v.version_number)
    assert (v1.row_count, v2.row_count) == (5, 6)
    assert v1.sha256 != v2.sha256
    assert storage.exists(v1.original_object_key)
    assert storage.exists(v2.original_object_key)

    detail = api_client.get(f"{DATASETS}/{dataset_id}", headers=alice).json()
    assert [v["version_number"] for v in detail["versions"]] == [2, 1]
    assert detail["latest_version_detail"]["row_count"] == 6


def test_name_cannot_be_combined_with_dataset_id(
    api_client: TestClient, alice: dict[str, str]
) -> None:
    dataset_id = upload(api_client, alice, SALES_CSV.encode()).json()["dataset"]["id"]

    response = upload(
        api_client, alice, SALES_CSV.encode(), data={"dataset_id": dataset_id, "name": "x"}
    )

    assert response.status_code == 400


# --- rejected uploads ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "filename", "content_type", "status", "code"),
    [
        (b"a,b\n1,2\n", "data.txt", "text/plain", 415, "UNSUPPORTED_FILE_TYPE"),
        (b"a,b\n1,2\n", "data.csv", "image/png", 415, "UNSUPPORTED_FILE_TYPE"),
        (b"\x89PNG\r\n\x1a\n", "data.csv", CSV_TYPE, 415, "UNSUPPORTED_FILE_TYPE"),
        (SALES_CSV.encode(), "data.xlsx", XLSX_TYPE, 415, "UNSUPPORTED_FILE_TYPE"),
        (b"", "data.csv", CSV_TYPE, 422, "EMPTY_DATASET"),
        (b"a,b,c\n", "data.csv", CSV_TYPE, 422, "EMPTY_DATASET"),
        (b"a,b\n1,2\n3,4,5\n", "data.csv", CSV_TYPE, 422, "MALFORMED_DATASET"),
        ("name\nZoë\n".encode("latin-1"), "data.csv", CSV_TYPE, 422, "MALFORMED_DATASET"),
        (b"PK\x03\x04garbage", "data.xlsx", XLSX_TYPE, 422, "MALFORMED_DATASET"),
    ],
)
def test_invalid_uploads_are_rejected_without_side_effects(
    api_client: TestClient,
    alice: dict[str, str],
    database: Database,
    storage: S3ObjectStorage,
    content: bytes,
    filename: str,
    content_type: str,
    status: int,
    code: str,
) -> None:
    response = upload(api_client, alice, content, filename=filename, content_type=content_type)

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert _versions(database) == []
    assert storage.delete_prefix("datasets/") == 0  # nothing was written to storage


def test_file_over_the_size_limit_is_rejected(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    settings = db_settings.model_copy(update={"max_upload_size_mb": 1})
    with TestClient(create_app(settings, database, storage)) as client:
        headers = register_and_login(client, "big@example.com")
        big = b"a,b\n" + b"1,2\n" * (300 * 1024)  # ~1.2 MB

        response = upload(client, headers, big)

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"


def test_upload_requires_authentication(api_client: TestClient) -> None:
    response = upload(api_client, {}, SALES_CSV.encode())

    assert response.status_code == 401


def test_missing_file_field_is_a_validation_error(
    api_client: TestClient, alice: dict[str, str]
) -> None:
    response = api_client.post(f"{DATASETS}/upload", headers=alice, data={"name": "x"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# --- listing, detail, delete ----------------------------------------------------------------


def test_list_is_paginated_newest_first(api_client: TestClient, alice: dict[str, str]) -> None:
    for name in ("first", "second", "third"):
        upload(api_client, alice, SALES_CSV.encode(), data={"name": name})

    page = api_client.get(DATASETS, headers=alice, params={"limit": 2, "offset": 0}).json()
    rest = api_client.get(DATASETS, headers=alice, params={"limit": 2, "offset": 2}).json()

    assert page["total"] == rest["total"] == 3
    assert [d["name"] for d in page["items"]] == ["third", "second"]
    assert [d["name"] for d in rest["items"]] == ["first"]
    assert page["items"][0]["latest_version"]["row_count"] == 5


def test_version_detail(api_client: TestClient, alice: dict[str, str]) -> None:
    body = upload(api_client, alice, SALES_CSV.encode()).json()
    dataset_id, version_id = body["dataset"]["id"], body["version"]["id"]

    response = api_client.get(f"{DATASETS}/{dataset_id}/versions/{version_id}", headers=alice)

    assert response.status_code == 200
    assert response.json()["profile"]["column_count"] == 7


def test_unknown_ids_are_404(api_client: TestClient, alice: dict[str, str]) -> None:
    missing = uuid.uuid4()

    assert api_client.get(f"{DATASETS}/{missing}", headers=alice).status_code == 404
    assert api_client.delete(f"{DATASETS}/{missing}", headers=alice).status_code == 404
    response = api_client.get(f"{DATASETS}/{missing}/versions/{uuid.uuid4()}", headers=alice)
    assert response.json()["error"]["code"] == "DATASET_VERSION_NOT_FOUND"


def test_delete_removes_rows_and_all_stored_objects(
    api_client: TestClient, alice: dict[str, str], database: Database, storage: S3ObjectStorage
) -> None:
    body = upload(api_client, alice, SALES_CSV.encode()).json()
    dataset_id = body["dataset"]["id"]
    upload(api_client, alice, SALES_CSV.encode(), data={"dataset_id": dataset_id})
    keys = [k for v in _versions(database) for k in (v.original_object_key, v.parquet_object_key)]
    assert all(storage.exists(k) for k in keys)

    response = api_client.delete(f"{DATASETS}/{dataset_id}", headers=alice)

    assert response.status_code == 204
    assert _versions(database) == []
    with database.session() as session:
        assert session.scalars(select(Dataset)).all() == []
    assert not any(storage.exists(k) for k in keys)
    assert api_client.get(f"{DATASETS}/{dataset_id}", headers=alice).status_code == 404
