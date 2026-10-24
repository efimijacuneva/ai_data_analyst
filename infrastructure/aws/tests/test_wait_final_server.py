"""infrastructure/docker/postgres/wait-final-server.sh against stand-ins for pg_isready and psql
that follow the official image's start on an empty volume, in real time: its init server (on
its socket only), its shutdown, then the final server (on TCP too). The real image is in
scripts/verify_database_setup.py."""

import os
import subprocess
import time
from pathlib import Path

import pytest

from conftest import REPO

SCRIPT = REPO / "infrastructure" / "docker" / "postgres" / "wait-final-server.sh"

# phases: "init:2,shutdown:2" seconds since the start, then the final server.
PG = r'''#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
elapsed = time.time() - float(Path(os.environ["FAKE_PG_START"]).read_text())
phase = "final"
for part in os.environ.get("FAKE_PG_PHASES", "").split(","):
    if part:
        name, seconds = part.split(":")
        if elapsed < float(seconds):
            phase = name
            break
        elapsed -= float(seconds)
tcp = "-h" in sys.argv
if os.path.basename(sys.argv[0]) == "psql":  # a session over the socket: SHOW listen_addresses
    if phase == "final" and not os.environ.get("FAKE_PG_NO_SESSION"):
        print("*")
        sys.exit(0)
    sys.exit(2)
codes = {"none": (2, 2), "init": (0, 2), "shutdown": (1, 2), "final": (0, 0)}  # (socket, tcp)
sys.exit(codes[phase][1 if tcp else 0])
'''


def _run(tmp_path: Path, limit: str, phases: str, **env: str) -> tuple[subprocess.CompletedProcess[str], float]:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for name in ("pg_isready", "psql"):
        (stubs / name).write_text(PG)
        (stubs / name).chmod(0o755)
    start = tmp_path / "start"
    start.write_text(str(time.time()))
    began = time.monotonic()
    result = subprocess.run(["sh", str(SCRIPT), limit], capture_output=True, text=True, timeout=60,
                            env={"PATH": f"{stubs}:{os.environ['PATH']}", "POSTGRES_USER": "ada_admin",
                                 "FAKE_PG_START": str(start), "FAKE_PG_PHASES": phases, **env})  # fmt: skip
    return result, time.monotonic() - began


def test_it_waits_through_the_init_server_and_its_shutdown_for_the_final_server(tmp_path: Path) -> None:
    result, took = _run(tmp_path, "30", "init:2,shutdown:2")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "the final PostgreSQL server is up (listen_addresses *)"
    assert 4 <= took < 10  # not before the final server, and soon after it


def test_a_final_server_that_starts_late_is_waited_for(tmp_path: Path) -> None:
    result, took = _run(tmp_path, "30", "none:1,init:1,shutdown:4")

    assert result.returncode == 0 and took >= 6, result.stderr


@pytest.mark.parametrize(("phases", "seen"), [
    ("init:100", "only the image's init server answers (on its socket, not over TCP)"),
    ("shutdown:100", "the server is starting or shutting down (it refuses connections)"),
    ("none:100", "no server answers"),
])  # fmt: skip
def test_no_final_server_within_the_time_is_a_failure_that_says_what_it_saw(tmp_path: Path, phases: str, seen: str) -> None:
    result, took = _run(tmp_path, "2", phases)

    assert result.returncode == 1
    assert result.stderr.strip() == f"the final PostgreSQL server was not up within 2 s (last seen: {seen})"
    assert took < 6  # bounded


def test_tcp_alone_is_not_enough_without_a_session_on_the_final_server(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "2", "", FAKE_PG_NO_SESSION="1")

    assert result.returncode == 1 and "no session on it could be read" in result.stderr


def test_the_time_limit_must_be_a_number(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "soon", "")

    assert result.returncode == 2 and "number of seconds" in result.stderr


def test_it_only_asks() -> None:
    script = SCRIPT.read_text()

    assert not any(word in script for word in ("DROP", "rm ", "initdb", "pg_ctl", "DELETE"))
    assert 'pg_isready -q -h 127.0.0.1 -p 5432' in script and 'psql -U "$user" -d postgres -qtAX -c "SHOW' in script
