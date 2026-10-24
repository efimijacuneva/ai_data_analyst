"""scripts/aws/leftovers.sh against a scripted AWS CLI: an error, missing credentials, a region
that is not enabled or an unanswered listing never reads as "nothing left"; it stays read-only."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from conftest import REPO

SCRIPT = REPO / "scripts" / "aws" / "leftovers.sh"

AWS = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
call = " ".join(sys.argv[1:])
with Path(os.environ["STUB_LOG"]).open("a") as f:
    f.write(call + "\n")
answers = json.loads(Path(os.environ["STUB_SCENARIO"]).read_text())
for pattern, answer in answers:
    if re.search(pattern, call):
        sys.stdout.write(answer.get("out", ""))
        sys.stderr.write(answer.get("err", ""))
        sys.exit(answer.get("exit", 0))
sys.exit(0)  # an empty answer
'''

DEFAULTS = [
    [r"^--version", {"out": "aws-cli/2.17.40 Python/3.11.9 Linux/6.1 exe/x86_64\n"}],
    [r"sts get-caller-identity", {"out": "123456789012\n"}],
    [r"ec2 describe-regions", {"out": "opt-in-not-required\n"}],
]


def _run(tmp_path: Path, *answers: list) -> tuple[subprocess.CompletedProcess[str], list[str]]:  # type: ignore[type-arg]
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "aws").write_text(AWS)
    (stubs / "aws").chmod(0o755)
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps([*answers, *DEFAULTS]))
    log = tmp_path / "aws.log"
    log.write_text("")
    result = subprocess.run(["sh", str(SCRIPT), "--region", "eu-central-1"], capture_output=True, text=True,
                            env={"PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log),
                                 "STUB_SCENARIO": str(scenario)}, timeout=60)  # fmt: skip
    return result, log.read_text().splitlines()


def test_an_empty_account_is_reported_clear(tmp_path: Path) -> None:
    result, _ = _run(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("nothing billable is left")
    assert "UNKNOWN" not in result.stdout


def test_a_stopped_instance_and_images_are_billable(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        [r"ec2 describe-instances", {"out": "i-0abc\tc7i-flex.large\tstopped\n"}],
        [r"ecr describe-repositories", {"out": "ai-data-analyst-backend\tai-data-analyst-host\n"}],
        [r"ecr list-images --repository-name ai-data-analyst-backend", {"out": "3\n"}],
        [r"ecr list-images --repository-name ai-data-analyst-host", {"out": "0\n"}],
    )

    assert result.returncode == 1
    assert "BILLABLE  EC2 instances (not terminated)\ni-0abc" in result.stdout
    assert "BILLABLE  ECR images in ai-data-analyst-backend\n3 images" in result.stdout
    assert "clear     ECR images in ai-data-analyst-host" in result.stdout


@pytest.mark.parametrize("failure", [
    [r"sts get-caller-identity", {"exit": 255, "err": "An error occurred (ExpiredToken): The security token included in the request is expired\n"}],
    [r"sts get-caller-identity", {"exit": 253, "err": "Unable to locate credentials.\n"}],
    [r"ec2 describe-regions", {"out": "not-opted-in\n"}],
    [r"ec2 describe-regions", {"exit": 254, "err": "An error occurred (UnauthorizedOperation)\n"}],
    [r"^--version", {"out": "aws-cli/1.33.0 Python/3.9\n"}],
])  # fmt: skip
def test_without_working_credentials_or_an_enabled_region_nothing_is_said(tmp_path: Path, failure: list) -> None:  # type: ignore[type-arg]
    result, calls = _run(tmp_path, failure)

    assert result.returncode == 2
    assert "nothing billable is left" not in result.stdout + result.stderr
    assert "INCOMPLETE" in result.stderr
    assert not any("describe-instances" in call for call in calls)  # stopped before any check


@pytest.mark.parametrize("failure", [
    [r"ec2 describe-instances", {"exit": 254, "err": "An error occurred (UnauthorizedOperation) when calling the DescribeInstances operation\n"}],
    [r"s3api list-buckets", {"exit": 254, "err": "An error occurred (AccessDenied) when calling the ListBuckets operation: Access Denied\n"}],
    [r"logs describe-log-groups", {"exit": 254, "err": "An error occurred (ThrottlingException): Rate exceeded\n"}],
    [r"ec2 describe-snapshots", {"exit": 255, "err": "Connection was closed before we received a valid response (a page cut off)\n"}],
    [r"ecr describe-repositories", {"exit": 254, "err": "An error occurred (AccessDeniedException)\n"}],
    [r"budgets describe-budgets", {"exit": 254, "err": "An error occurred (AccessDeniedException)\n"}],
])  # fmt: skip
def test_a_check_that_fails_is_unknown_and_the_result_incomplete(tmp_path: Path, failure: list) -> None:  # type: ignore[type-arg]
    result, _ = _run(tmp_path, failure)

    assert result.returncode == 2
    assert "UNKNOWN" in result.stdout and failure[1]["err"].split("\n")[0] in result.stdout
    assert "nothing billable is left" not in result.stdout


def test_one_repository_that_cannot_be_listed_is_unknown(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        [r"ecr describe-repositories", {"out": "ai-data-analyst-backend\n"}],
        [r"ecr list-images", {"exit": 254, "err": "An error occurred (RepositoryNotFoundException)\n"}],
    )

    assert result.returncode == 2
    assert "UNKNOWN   ECR images in ai-data-analyst-backend: An error occurred (RepositoryNotFoundException)" in result.stdout


def test_the_projects_alarms_left_mean_the_cost_is_not_cleared(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, [r"cloudwatch describe-alarms", {"out": "ada-acceptance-oom\nada-acceptance-idle-stop\n"}])

    assert result.returncode == 1
    assert "BILLABLE  CloudWatch alarms ada-*\nada-acceptance-oom" in result.stdout
    assert "nothing billable is left" not in result.stdout


def test_it_only_reads(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, [r"ec2 describe-instances", {"out": "i-0abc\tc7i-flex.large\trunning\n"}])

    services = r"\b(?:ec2|s3api|logs|ecr|cloudwatch|sns|ssm|iam|budgets|sts) ([a-z-]+)"
    verbs = {verb for call in calls for verb in re.findall(services, call)}
    assert len(verbs) >= 10 and all(v.startswith(("describe-", "list-", "get-")) for v in verbs), verbs
