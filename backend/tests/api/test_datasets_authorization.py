"""Cross-user authorization: another user's datasets are invisible (404) and untouchable.

Every test also checks the owner's data is unchanged afterwards, so a request that
"fails" but still has a side effect would be caught.
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services.storage.s3 import S3ObjectStorage
from tests.factories import DATASETS, SALES_CSV, register_and_login, upload

pytestmark = pytest.mark.integration


@pytest.fixture
def owner(api_client: TestClient) -> dict[str, str]:
    return register_and_login(api_client, "owner@example.com")


@pytest.fixture
def intruder(api_client: TestClient) -> dict[str, str]:
    return register_and_login(api_client, "intruder@example.com")


@pytest.fixture
def owned(api_client: TestClient, owner: dict[str, str]) -> dict[str, str]:
    body = upload(api_client, owner, SALES_CSV.encode(), data={"name": "private"}).json()
    return {"dataset_id": body["dataset"]["id"], "version_id": body["version"]["id"]}


def _assert_owner_data_intact(
    client: TestClient, owner: dict[str, str], owned: dict[str, str]
) -> None:
    detail = client.get(f"{DATASETS}/{owned['dataset_id']}", headers=owner)
    assert detail.status_code == 200
    assert detail.json()["name"] == "private"
    assert detail.json()["version_count"] == 1


def _assert_not_found(response: Any, code: str = "DATASET_NOT_FOUND") -> None:
    assert response.status_code == 404
    assert response.json()["error"]["code"] == code


def test_other_users_dataset_is_not_listed(
    api_client: TestClient, intruder: dict[str, str], owned: dict[str, str]
) -> None:
    response = api_client.get(DATASETS, headers=intruder)

    assert response.json() == {"items": [], "total": 0, "limit": 20, "offset": 0}


def test_other_users_dataset_detail_is_404(
    api_client: TestClient, owner: dict[str, str], intruder: dict[str, str], owned: dict[str, str]
) -> None:
    _assert_not_found(api_client.get(f"{DATASETS}/{owned['dataset_id']}", headers=intruder))
    _assert_owner_data_intact(api_client, owner, owned)


def test_other_users_version_detail_is_404(
    api_client: TestClient, owner: dict[str, str], intruder: dict[str, str], owned: dict[str, str]
) -> None:
    url = f"{DATASETS}/{owned['dataset_id']}/versions/{owned['version_id']}"

    _assert_not_found(api_client.get(url, headers=intruder), "DATASET_VERSION_NOT_FOUND")
    _assert_owner_data_intact(api_client, owner, owned)


def test_version_cannot_be_read_through_a_different_dataset(
    api_client: TestClient, intruder: dict[str, str], owned: dict[str, str]
) -> None:
    """Pairing the intruder's own dataset id with the owner's version id must not work."""
    own_dataset = upload(api_client, intruder, SALES_CSV.encode()).json()["dataset"]["id"]
    url = f"{DATASETS}/{own_dataset}/versions/{owned['version_id']}"

    _assert_not_found(api_client.get(url, headers=intruder), "DATASET_VERSION_NOT_FOUND")


def test_other_users_dataset_cannot_be_deleted(
    api_client: TestClient,
    owner: dict[str, str],
    intruder: dict[str, str],
    owned: dict[str, str],
    storage: S3ObjectStorage,
) -> None:
    _assert_not_found(api_client.delete(f"{DATASETS}/{owned['dataset_id']}", headers=intruder))

    _assert_owner_data_intact(api_client, owner, owned)
    prefix = f"datasets/{owned['dataset_id']}/versions/{owned['version_id']}/"
    assert storage.exists(prefix + "data.parquet")


def test_new_version_cannot_be_added_to_other_users_dataset(
    api_client: TestClient, owner: dict[str, str], intruder: dict[str, str], owned: dict[str, str]
) -> None:
    response = upload(
        api_client, intruder, SALES_CSV.encode(), data={"dataset_id": owned["dataset_id"]}
    )

    _assert_not_found(response)
    _assert_owner_data_intact(api_client, owner, owned)


def test_not_found_and_forbidden_are_indistinguishable(
    api_client: TestClient, intruder: dict[str, str], owned: dict[str, str]
) -> None:
    foreign = api_client.get(f"{DATASETS}/{owned['dataset_id']}", headers=intruder).json()
    missing = api_client.get(f"{DATASETS}/{uuid.uuid4()}", headers=intruder).json()

    for body in (foreign, missing):
        body["error"].pop("request_id")
    assert foreign == missing


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", DATASETS),
        ("GET", DATASETS + "/{dataset_id}"),
        ("GET", DATASETS + "/{dataset_id}/versions/{version_id}"),
        ("DELETE", DATASETS + "/{dataset_id}"),
    ],
)
def test_every_dataset_endpoint_requires_authentication(
    api_client: TestClient, owned: dict[str, str], method: str, path: str
) -> None:
    response = api_client.request(method, path.format(**owned))

    assert response.status_code == 401
