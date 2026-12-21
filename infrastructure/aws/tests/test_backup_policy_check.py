"""backup_policy_check.py against stubbed S3 answers: a bucket that enforces its policy passes,
one that lets anything through fails. The real answers come from S3 at the pre-flight."""

import importlib.util
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

_SPEC = importlib.util.spec_from_file_location(
    "backup_policy_check", Path(__file__).resolve().parents[1] / "bin" / "backup_policy_check.py"
)
assert _SPEC and _SPEC.loader
check: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)


def _client() -> Any:
    return boto3.client("s3", region_name="eu-central-1", aws_access_key_id="test",
                        aws_secret_access_key="test")  # fmt: skip


def _enforcing(stub: Stubber, *, unconditional_accepted: bool = False) -> None:
    if unconditional_accepted:
        stub.add_response("put_object", {})
    else:
        stub.add_client_error("put_object", "AccessDenied", http_status_code=403)
    stub.add_response("put_object", {})
    stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
    for operation in ("delete_object", "get_object", "list_objects_v2", "put_object_retention"):
        stub.add_client_error(operation, "AccessDenied", http_status_code=403)


def test_a_bucket_that_enforces_its_policy_passes(capsys: pytest.CaptureFixture[str]) -> None:
    client = _client()
    with Stubber(client) as stub:
        _enforcing(stub)

        assert check.main(["--bucket", "backups"], client) == 0
        stub.assert_no_pending_responses()

    assert capsys.readouterr().out.count('"ok": true') == 7


def test_a_bucket_that_takes_unconditional_writes_fails(capsys: pytest.CaptureFixture[str]) -> None:
    client = _client()
    with Stubber(client) as stub:
        _enforcing(stub, unconditional_accepted=True)

        assert check.main(["--bucket", "backups"], client) == 1

    first = capsys.readouterr().out.splitlines()[0]
    assert '"ok": false' in first and "without If-None-Match" in first
