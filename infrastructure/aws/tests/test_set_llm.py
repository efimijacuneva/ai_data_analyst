"""scripts/aws/set-llm.sh against a recording AWS CLI: the key never reaches a command line or
the output, values the host would refuse are never stored, and --off removes everything."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import REPO

SCRIPT = REPO / "scripts" / "aws" / "set-llm.sh"
KEY = "gsk_" + "k" * 52

# Records each call, and the JSON a --cli-input-json file held when it was read.
AWS = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
entry = {"args": args}
for arg in args:
    if arg.startswith("file://"):
        entry["input"] = json.loads(Path(arg[len("file://"):]).read_text())
with Path(os.environ["STUB_LOG"]).open("a") as f:
    f.write(json.dumps(entry) + "\n")
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
'''


def _run(tmp_path: Path, *args: str, key: str = KEY, exit_code: int = 0) -> tuple[subprocess.CompletedProcess[str], list[dict]]:  # type: ignore[type-arg]
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "aws").write_text(AWS)
    (stubs / "aws").chmod(0o755)
    log = tmp_path / "aws.log"
    log.write_text("")
    result = subprocess.run(["sh", str(SCRIPT), "--environment", "acceptance", "--region", "eu-north-1", *args],
                            input=f"{key}\n", capture_output=True, text=True,
                            env={"PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log),
                                 "STUB_EXIT": str(exit_code), "TMPDIR": str(tmp_path)}, timeout=60)  # fmt: skip
    return result, [json.loads(line) for line in log.read_text().splitlines()]


def _stored(calls: list[dict]) -> dict[str, str]:  # type: ignore[type-arg]
    """name -> value of every put-parameter, in order."""
    stored = {}
    for call in calls:
        args = call["args"]
        if args[:2] != ["ssm", "put-parameter"]:
            continue
        if "input" in call:
            stored[call["input"]["Name"]] = call["input"]["Value"]
        else:
            stored[args[args.index("--name") + 1]] = args[args.index("--value") + 1]
    return stored


def test_groq_by_default_with_the_key_through_a_private_file_only(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _stored(calls) == {
        "/ada/acceptance/secret/llm_api_key": KEY,
        "/ada/acceptance/config/llm_model": "openai/gpt-oss-120b",
        "/ada/acceptance/config/llm_base_url": "https://api.groq.com/openai/v1",
        "/ada/acceptance/config/llm_provider": "openai_compatible",
    }
    secret = next(c for c in calls if "input" in c)
    assert secret["input"]["Type"] == "SecureString" and secret["input"]["Overwrite"] is True
    assert all(KEY not in " ".join(c["args"]) for c in calls)  # never on a command line
    assert KEY not in result.stdout + result.stderr
    assert list(_stored(calls))[-1] == "/ada/acceptance/config/llm_provider"  # the provider last
    assert all("--region" in c["args"] and "eu-north-1" in c["args"] for c in calls)
    assert not any(p.name.startswith("tmp") for p in tmp_path.iterdir() if p.is_dir())  # file removed


def test_anthropic_without_a_base_url_removes_the_old_one(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--provider", "anthropic", "--model", "claude-opus-5-5", "--no-base-url",
                         key="sk-ant-api03-" + "x" * 40)  # fmt: skip

    assert result.returncode == 0, result.stderr
    stored = _stored(calls)
    assert stored["/ada/acceptance/config/llm_provider"] == "anthropic"
    assert "/ada/acceptance/config/llm_base_url" not in stored
    assert any(c["args"][:2] == ["ssm", "delete-parameters"] and "/ada/acceptance/config/llm_base_url" in c["args"]
               for c in calls)  # fmt: skip


def test_off_deletes_all_four_and_reads_no_key(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--off")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1 and calls[0]["args"][:2] == ["ssm", "delete-parameters"]
    for name in ("config/llm_provider", "config/llm_model", "config/llm_base_url", "secret/llm_api_key"):
        assert f"/ada/acceptance/{name}" in calls[0]["args"]


@pytest.mark.parametrize(
    ("args", "key"),
    [
        (("--provider", "fake"), KEY),
        (("--model", "gpt oss"), KEY),
        (("--base-url", "http://api.groq.com/openai/v1"), KEY),
        (("--no-base-url",), KEY),  # openai_compatible needs one
        ((), "short"),
        ((), KEY + '"}, "Type": "String'),  # no JSON injection
        ((), ""),
    ],
)
def test_values_the_host_would_refuse_are_never_stored(tmp_path: Path, args: tuple[str, ...], key: str) -> None:
    result, calls = _run(tmp_path, *args, key=key)

    assert result.returncode == 2
    assert calls == []
    assert KEY not in result.stdout + result.stderr


def test_an_aws_error_stops_before_the_provider_is_set(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, exit_code=254)

    assert result.returncode != 0
    assert "/ada/acceptance/config/llm_provider" not in _stored(calls)
