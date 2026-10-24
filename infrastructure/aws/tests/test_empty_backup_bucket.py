"""scripts/aws/empty-backup-bucket.sh against a scripted AWS CLI: nothing is deleted while a
version is locked, the governance bypass is never used, and an error never reads as "empty"."""

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from conftest import REPO

SCRIPT = REPO / "scripts" / "aws" / "empty-backup-bucket.sh"
BUCKET = "ada-acceptance-backups-123456789012"

AWS = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
call = " ".join(sys.argv[1:])
with Path(os.environ["STUB_LOG"]).open("a") as f:
    f.write(call + "\n")
state = Path(os.environ["STUB_STATE"])
s = json.loads(state.read_text())
fail = s.get("fail", "")
if fail and fail in call:
    sys.stderr.write("An error occurred (AccessDenied) when calling the operation: Access Denied\n")
    sys.exit(254)
args = sys.argv[1:]
if "list-object-versions" in call:
    for key, version, _ in s["versions"]:
        print(f"{key}\t{version}")
elif "get-object-retention" in call:
    version = args[args.index("--version-id") + 1]
    until = next(u for _, v, u in s["versions"] if v == version)
    if until is None:
        sys.stderr.write("An error occurred (NoSuchObjectLockConfiguration)\n")
        sys.exit(254)
    print(until)
elif "delete-objects" in call:
    batch = json.loads(Path(args[args.index("--delete") + 1].removeprefix("file://")).read_text())
    gone = {o["VersionId"] for o in batch["Objects"]}
    s["versions"] = [v for v in s["versions"] if v[1] not in gone]
    state.write_text(json.dumps(s))
    print("None")
'''


def _run(tmp: Path, versions: list, *args: str, fail: str = "") -> tuple[subprocess.CompletedProcess[str], list[str], dict]:  # type: ignore[type-arg]
    stubs = tmp / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "aws").write_text(AWS)
    (stubs / "aws").chmod(0o755)
    state = tmp / "state.json"
    state.write_text(json.dumps({"versions": versions, "fail": fail}))
    log = tmp / "aws.log"
    log.write_text("")
    result = subprocess.run(["sh", str(SCRIPT), "--bucket", BUCKET, "--region", "eu-central-1", *args],
                            capture_output=True, text=True, timeout=60,
                            env={"PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log),
                                 "STUB_STATE": str(state)})  # fmt: skip
    return result, log.read_text().splitlines(), json.loads(state.read_text())


def _when(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _backups(*untils: str | None) -> list:  # type: ignore[type-arg]
    return [[f"postgres/ada/ada-2026102{i}T030000Z-0a1b2c.dump", f"v{i}Xa_b-c", until] for i, until in enumerate(untils)]


def test_nothing_is_deleted_while_a_version_is_locked(tmp_path: Path) -> None:
    result, calls, state = _run(tmp_path, _backups(_when(-30), _when(5)), "--delete")

    assert result.returncode == 1 and "still locked: nothing was deleted" in result.stdout
    assert not any("delete-objects" in c for c in calls) and len(state["versions"]) == 2


def test_once_nothing_is_locked_every_version_goes_and_the_bucket_is_checked_empty(tmp_path: Path) -> None:
    versions = _backups(_when(-30), _when(-1), None) + [["postgres/mlflow/mlflow-x.sha256", "dm1", None]]

    result, calls, state = _run(tmp_path, versions, "--delete")

    assert result.returncode == 0, result.stdout + result.stderr
    assert state["versions"] == [] and "is empty" in result.stdout
    assert sum("list-object-versions" in c for c in calls) == 2  # listed again after the deletion


def test_without_delete_it_only_lists(tmp_path: Path) -> None:
    result, calls, state = _run(tmp_path, _backups(_when(-2)))

    assert result.returncode == 0 and "run again with --delete" in result.stdout
    assert not any("delete-objects" in c for c in calls) and len(state["versions"]) == 1


def test_the_governance_bypass_is_never_used(tmp_path: Path) -> None:
    _, locked_calls, _ = _run(tmp_path, _backups(_when(5)), "--delete")
    _, calls, _ = _run(tmp_path, _backups(_when(-5)), "--delete")

    assert not any("bypass" in c.lower() for c in locked_calls + calls)


def test_an_aws_error_stops_it_and_never_reads_as_empty(tmp_path: Path) -> None:
    for fail in ("list-object-versions", "get-object-retention", "delete-objects"):
        result, _, state = _run(tmp_path, _backups(_when(-5)), "--delete", fail=fail)

        assert result.returncode == 2, fail
        assert "is empty" not in result.stdout and "STOPPED" in result.stderr, fail


def test_an_object_that_is_not_a_backup_is_left_for_a_person(tmp_path: Path) -> None:
    for key in ("notes/readme.txt", "postgres/_policy-check/anything", "postgres/_policy-check/20261023T010203Z-0a1b2c3d/x",
                "postgres/other/ada.dump"):
        result, calls, _ = _run(tmp_path, [[key, "v1", None]], "--delete")

        assert result.returncode == 2 and "neither a backup nor the policy check's" in result.stderr, key
        assert not any("delete-objects" in c for c in calls), key


def test_the_policy_checks_object_goes_with_the_backups_once_its_lock_expired(tmp_path: Path) -> None:
    # bin/backup_policy_check.py leaves postgres/_policy-check/<UTC stamp>-<8 hex>, locked like a backup.
    versions = [*_backups(_when(-3)), ["postgres/_policy-check/20261023T010203Z-0a1b2c3d", "pv1", _when(-2)]]

    result, calls, state = _run(tmp_path, versions, "--delete")

    assert result.returncode == 0, result.stdout + result.stderr
    assert state["versions"] == []
    assert any("get-object-retention" in c and "_policy-check" in c for c in calls)  # its lock was checked


def test_a_policy_check_object_still_locked_blocks_the_emptying(tmp_path: Path) -> None:
    versions = [*_backups(_when(-3)), ["postgres/_policy-check/20261023T010203Z-0a1b2c3d", "pv1", _when(4)]]

    result, calls, state = _run(tmp_path, versions, "--delete")

    assert result.returncode == 1 and "still locked" in result.stdout
    assert not any("delete-objects" in c for c in calls) and len(state["versions"]) == 2


def test_only_an_ada_backup_bucket(tmp_path: Path) -> None:
    result = subprocess.run(["sh", str(SCRIPT), "--bucket", "someone-elses-bucket", "--region", "eu-central-1"],
                            capture_output=True, text=True)  # fmt: skip

    assert result.returncode == 2 and "only an ADA backup bucket" in result.stderr
