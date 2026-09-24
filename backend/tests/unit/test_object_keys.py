"""Object-key conventions and namespace validation."""

import uuid

import pytest

from app.services.data.formats import FileFormat
from app.services.storage import keys
from app.services.storage.base import InvalidObjectKeyError, validate_object_key

DATASET = uuid.UUID("11111111-1111-1111-1111-111111111111")
VERSION = uuid.UUID("22222222-2222-2222-2222-222222222222")


def test_key_layout() -> None:
    assert keys.dataset_prefix(DATASET) == f"datasets/{DATASET}/"
    assert (
        keys.dataset_version_prefix(DATASET, VERSION) == f"datasets/{DATASET}/versions/{VERSION}/"
    )
    assert (
        keys.original_upload_key(DATASET, VERSION, FileFormat.XLSX)
        == f"datasets/{DATASET}/versions/{VERSION}/original/source.xlsx"
    )
    assert (
        keys.parquet_key(DATASET, VERSION) == f"datasets/{DATASET}/versions/{VERSION}/data.parquet"
    )


def test_original_and_parquet_are_separate_objects_in_the_version_prefix() -> None:
    prefix = keys.dataset_version_prefix(DATASET, VERSION)
    original = keys.original_upload_key(DATASET, VERSION, FileFormat.CSV)
    parquet = keys.parquet_key(DATASET, VERSION)

    assert original != parquet
    assert original.startswith(prefix)
    assert parquet.startswith(prefix)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/datasets/x",
        "datasets/../../etc/passwd",
        "datasets/./x",
        "datasets//x",
        "datasets\\x",
        "datasets/x\x00y",
        "datasets/x\ny",
        "datasets/ spaced",
        "datasets/.hidden",
        "a" * 600,
        "datasets/%2e%2e/x",
    ],
)
def test_unsafe_keys_are_rejected(key: str) -> None:
    with pytest.raises(InvalidObjectKeyError):
        validate_object_key(key)


def test_prefix_validation_allows_single_trailing_slash_only() -> None:
    assert validate_object_key("datasets/abc/", prefix=True) == "datasets/abc/"
    with pytest.raises(InvalidObjectKeyError):
        validate_object_key("datasets/abc/", prefix=False)
    with pytest.raises(InvalidObjectKeyError):
        validate_object_key("datasets/abc//", prefix=True)
