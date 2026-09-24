"""S3ObjectStorage against the real S3 API (local SeaweedFS test bucket)."""

import uuid
from pathlib import Path

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from app.services.storage.base import (
    InvalidObjectKeyError,
    ObjectNotFoundError,
    StorageUnavailableError,
)
from app.services.storage.s3 import S3ObjectStorage
from tests.conftest import make_settings

pytestmark = pytest.mark.integration


def _key(name: str) -> str:
    return f"datasets/{uuid.uuid4()}/versions/{uuid.uuid4()}/{name}"


def test_put_download_exists_delete(storage: S3ObjectStorage, tmp_path: Path) -> None:
    source = tmp_path / "in.csv"
    source.write_bytes(b"a,b\n1,2\n")
    key = _key("original/source.csv")

    storage.put_file(key, source, content_type="text/csv")
    assert storage.exists(key)
    storage.download_file(key, tmp_path / "out.csv")
    assert (tmp_path / "out.csv").read_bytes() == b"a,b\n1,2\n"

    storage.delete(key)
    assert not storage.exists(key)


def test_large_file_uses_multipart_and_roundtrips(storage: S3ObjectStorage, tmp_path: Path) -> None:
    source = tmp_path / "big.bin"
    source.write_bytes(bytes(range(256)) * (40 * 1024 * 4))  # 40 MiB > 8 MiB multipart threshold
    key = _key("data.parquet")

    storage.put_file(key, source, content_type="application/octet-stream")
    storage.download_file(key, tmp_path / "back.bin")

    assert (tmp_path / "back.bin").read_bytes() == source.read_bytes()


def test_delete_prefix_removes_only_that_prefix(storage: S3ObjectStorage, tmp_path: Path) -> None:
    source = tmp_path / "f"
    source.write_bytes(b"x")
    doomed, kept = uuid.uuid4(), uuid.uuid4()
    for dataset in (doomed, kept):
        for name in ("a", "b/c", "b/d"):
            storage.put_file(f"datasets/{dataset}/{name}", source, content_type="text/plain")

    deleted = storage.delete_prefix(f"datasets/{doomed}/")

    assert deleted == 3
    assert not storage.exists(f"datasets/{doomed}/b/c")
    assert storage.exists(f"datasets/{kept}/b/c")


def test_delete_prefix_requires_a_trailing_slash(storage: S3ObjectStorage) -> None:
    with pytest.raises(ValueError, match="ending with"):
        storage.delete_prefix(f"datasets/{uuid.uuid4()}")


def test_missing_object(storage: S3ObjectStorage, tmp_path: Path) -> None:
    key = _key("missing.csv")

    assert storage.exists(key) is False
    with pytest.raises(ObjectNotFoundError):
        storage.download_file(key, tmp_path / "x")


def test_unsafe_keys_never_reach_the_network(storage: S3ObjectStorage, tmp_path: Path) -> None:
    source = tmp_path / "f"
    source.write_bytes(b"x")

    for key in ("../escape", "datasets/../../x", "/abs/path", "datasets/a\\b"):
        with pytest.raises(InvalidObjectKeyError):
            storage.put_file(key, source, content_type="text/plain")


def test_check_succeeds_for_existing_bucket(storage: S3ObjectStorage) -> None:
    storage.check()


def test_check_fails_for_missing_bucket(s3_test_settings: dict[str, object]) -> None:
    settings = make_settings(**{**s3_test_settings, "aws_s3_bucket": "does-not-exist-test"})

    with pytest.raises(StorageUnavailableError):
        S3ObjectStorage.from_settings(settings).check()


def test_wrong_credentials_are_rejected(s3_test_settings: dict[str, object]) -> None:
    settings = make_settings(**{**s3_test_settings, "aws_secret_access_key": "wrong-secret-value"})

    with pytest.raises(StorageUnavailableError):
        S3ObjectStorage.from_settings(settings).check()


def test_anonymous_access_is_refused(
    storage: S3ObjectStorage, s3_test_settings: dict[str, object], tmp_path: Path
) -> None:
    """The emulator must not run in allow-all mode (it would if no identity were set)."""
    source = tmp_path / "f"
    source.write_bytes(b"secret")
    key = _key("original/source.csv")
    storage.put_file(key, source, content_type="text/csv")

    from botocore import UNSIGNED

    anonymous = boto3.client(
        "s3",
        endpoint_url=str(s3_test_settings["s3_endpoint_url"]),
        region_name="eu-central-1",
        config=Config(signature_version=UNSIGNED, s3={"addressing_style": "path"}),
    )
    with pytest.raises(ClientError) as exc_info:
        anonymous.get_object(Bucket=storage.bucket, Key=key)

    assert exc_info.value.response["Error"]["Code"] in {"AccessDenied", "403"}


def test_every_operation_maps_outages_to_storage_unavailable(tmp_path: Path) -> None:
    unreachable = S3ObjectStorage.from_settings(make_settings())  # endpoint 127.0.0.1:1
    source = tmp_path / "f"
    source.write_bytes(b"x")
    key = _key("a.csv")

    for operation in (
        lambda: unreachable.put_file(key, source, content_type="text/csv"),
        lambda: unreachable.download_file(key, tmp_path / "out"),
        lambda: unreachable.exists(key),
        lambda: unreachable.delete(key),
        lambda: unreachable.delete_prefix("datasets/"),
        unreachable.check,
    ):
        with pytest.raises(StorageUnavailableError):
            operation()


def test_access_denied_is_not_mistaken_for_missing(
    s3_test_settings: dict[str, object], tmp_path: Path
) -> None:
    denied = S3ObjectStorage.from_settings(
        make_settings(**{**s3_test_settings, "aws_secret_access_key": "wrong-secret-value"})
    )

    with pytest.raises(StorageUnavailableError):
        denied.exists(_key("a.csv"))  # must not report "does not exist"
    with pytest.raises(StorageUnavailableError):
        denied.download_file(_key("a.csv"), tmp_path / "x")


def test_ensure_bucket_creates_once(s3_test_settings: dict[str, object]) -> None:
    bucket = f"tmp-{uuid.uuid4().hex[:12]}-test"
    storage = S3ObjectStorage.from_settings(
        make_settings(**{**s3_test_settings, "aws_s3_bucket": bucket})
    )
    try:
        assert storage.ensure_bucket() is True
        assert storage.ensure_bucket() is False
        storage.check()
    finally:
        storage._client.delete_bucket(Bucket=bucket)


def test_init_bucket_refuses_to_run_against_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.storage import init_bucket

    monkeypatch.setattr(init_bucket, "get_settings", lambda: make_settings(s3_endpoint_url=None))

    with pytest.raises(SystemExit, match="Terraform"):
        init_bucket.main()


def test_init_bucket_creates_the_configured_bucket(
    s3_test_settings: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.storage import init_bucket

    bucket = f"tmp-{uuid.uuid4().hex[:12]}-test"
    settings = make_settings(**{**s3_test_settings, "aws_s3_bucket": bucket})
    monkeypatch.setattr(init_bucket, "get_settings", lambda: settings)
    try:
        init_bucket.main()
        S3ObjectStorage.from_settings(settings).check()
    finally:
        S3ObjectStorage.from_settings(settings)._client.delete_bucket(Bucket=bucket)
