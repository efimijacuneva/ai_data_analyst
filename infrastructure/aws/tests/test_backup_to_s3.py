"""backup_to_s3.py against a stubbed S3 client: what is uploaded, in which order, with which
conditions, and what is refused. The bucket's own enforcement is checked on AWS (pre-flight)."""

import base64
import hashlib
import importlib.util
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import ANY, Stubber

_SPEC = importlib.util.spec_from_file_location(
    "backup_to_s3", Path(__file__).resolve().parents[1] / "bin" / "backup_to_s3.py"
)
assert _SPEC and _SPEC.loader
backup_to_s3: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backup_to_s3)

NAME = "ada-20261022T030000Z-0a1b2c"


def _backup(folder: Path, *, verified: bool = True, stale_marker: bool = False) -> Path:
    dump, manifest = folder / f"{NAME}.dump", folder / f"{NAME}.manifest"
    dump.write_bytes(b"PGDMP fake dump")
    manifest.write_text("public.users\t3\n")
    sums = folder / f"{NAME}.sha256"
    sums.write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in (dump, manifest)))
    if verified:
        bound = "0" * 64 if stale_marker else hashlib.sha256(sums.read_bytes()).hexdigest()
        (folder / f"{NAME}.verified").write_text(f"{bound} 2026-10-22T03:05:00Z\n")
    return folder / NAME


def _client() -> Any:
    return boto3.client("s3", region_name="eu-central-1", aws_access_key_id="test",
                        aws_secret_access_key="test")  # fmt: skip


def _expect(stub: Stubber, folder: Path, suffix: str) -> None:
    digest = hashlib.sha256((folder / f"{NAME}{suffix}").read_bytes()).digest()
    stub.add_response("put_object", {}, {
        "Bucket": "backups", "Key": f"postgres/ada/{NAME}{suffix}", "Body": ANY, "IfNoneMatch": "*",
        "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": base64.b64encode(digest).decode(),
    })  # fmt: skip


def test_every_file_is_uploaded_in_order_never_replacing_one(tmp_path: Path) -> None:
    base = _backup(tmp_path)
    client = _client()
    with Stubber(client) as stub:
        for suffix in (".dump", ".manifest", ".sha256", ".verified"):  # the checksums last but one
            _expect(stub, tmp_path, suffix)

        assert backup_to_s3.main(["--bucket", "backups", str(base)], client) == 0
        stub.assert_no_pending_responses()


def test_an_object_already_there_counts_as_uploaded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _backup(tmp_path, verified=False)
    client = _client()
    with Stubber(client) as stub:
        stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
        _expect(stub, tmp_path, ".manifest")
        _expect(stub, tmp_path, ".sha256")

        assert backup_to_s3.main(["--bucket", "backups", str(base)], client) == 0

    assert "present s3://backups/postgres/ada/" + NAME + ".dump" in capsys.readouterr().out


def test_any_other_refusal_fails_the_backup(tmp_path: Path) -> None:
    base = _backup(tmp_path)
    client = _client()
    with Stubber(client) as stub:
        stub.add_client_error("put_object", "AccessDenied", http_status_code=403)

        assert backup_to_s3.main(["--bucket", "backups", str(base)], client) == 1


@pytest.mark.parametrize("damage", ["manifest missing", "dump changed", "checksums incomplete", "bad name"])
def test_an_incomplete_or_changed_backup_is_not_uploaded_at_all(tmp_path: Path, damage: str) -> None:
    base = _backup(tmp_path)
    if damage == "manifest missing":
        (tmp_path / f"{NAME}.manifest").unlink()
    elif damage == "dump changed":
        (tmp_path / f"{NAME}.dump").write_bytes(b"something else")
    elif damage == "checksums incomplete":
        sums = tmp_path / f"{NAME}.sha256"
        sums.write_text(sums.read_text().splitlines()[0] + "\n")
    else:
        base = tmp_path / "notes"
    client = _client()
    with Stubber(client):  # any call would fail: none is expected
        assert backup_to_s3.main(["--bucket", "backups", str(base)], client) == 1


def test_a_stale_marker_stays_behind(tmp_path: Path) -> None:
    base = _backup(tmp_path, stale_marker=True)
    client = _client()
    with Stubber(client) as stub:
        for suffix in (".dump", ".manifest", ".sha256"):
            _expect(stub, tmp_path, suffix)

        assert backup_to_s3.main(["--bucket", "backups", str(base)], client) == 0
        stub.assert_no_pending_responses()


def test_a_dry_run_makes_no_call(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _backup(tmp_path)

    assert backup_to_s3.main(["--bucket", "backups", "--dry-run", str(base)], client=object()) == 0

    assert capsys.readouterr().out.count("(dry run) s3://backups/postgres/ada/") == 4
