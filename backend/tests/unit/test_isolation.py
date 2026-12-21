"""Heavy steps in child processes: results, errors, and that a child is always stopped.

The children here are real (forked from the fork server, as in production). A child is
"gone" once it no longer exists or is a zombie: either way it has exited and holds no
memory.
"""

import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
import tracemalloc
from multiprocessing import forkserver
from pathlib import Path
from typing import Any

import pytest

from app.core import isolation
from app.core.admission import (
    Admission,
    AdmissionInterruptedError,
    MemoryPermitStore,
    Permit,
    PermitStoreError,
    ServerBusyError,
    waiting_as_job,
)
from app.core.errors import BadRequestError
from app.core.isolation import (
    MIB,
    StepAnswerTooLargeError,
    StepFailedError,
    StepMemoryError,
    StepTimeoutError,
    run_isolated,
    start_fork_server,
)
from tests import isolation_targets as targets
from tests.conftest import make_settings
from tests.process_helpers import Watch, gone, pids, wait_until

BACKEND_DIR = Path(__file__).resolve().parents[2]
LEASE = 5  # the shortest lease the settings allow: revocations within seconds
PARENT = """
import sys
from pathlib import Path
from app.core.isolation import run_isolated
from tests.isolation_targets import sleep_forever
run_isolated(sleep_forever, Path(sys.argv[1]))
"""


@pytest.fixture(autouse=True)
def _fork_server_running() -> None:
    start_fork_server()  # as the API and the worker do at start-up


# --- results and errors ----------------------------------------------------------------------


def test_a_child_returns_its_result() -> None:
    assert run_isolated(targets.echo, {"rows": [1, 2, 3]}) == {"rows": [1, 2, 3]}


def test_coded_errors_come_back_as_the_same_exception() -> None:
    with pytest.raises(ServerBusyError) as busy:
        run_isolated(targets.busy, None)
    with pytest.raises(BadRequestError) as bad:
        run_isolated(targets.bad_request, None)

    assert busy.value.headers == {"Retry-After": "10"}
    assert busy.value.details == {"operation": "upload", "retry_after_seconds": 10}
    assert (bad.value.code, bad.value.message, bad.value.details) == (
        "X_INVALID_ROW", "Row 3 is invalid.", {"row": 3},
    )  # fmt: skip
    assert bad.value.status_code == 400


def test_other_errors_come_back_as_their_type_name_only(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO), pytest.raises(StepFailedError) as caught:
        run_isolated(targets.internal, None)

    assert str(caught.value) == "ValueError"
    assert "/etc/passwd" not in caplog.text
    assert "isolated_step_failed" in caplog.text


@pytest.mark.parametrize(
    ("target", "error"),
    [
        (targets.exhaust_memory, StepMemoryError),
        (targets.unpicklable, StepFailedError),  # an answer that cannot be sent: no hang
        (targets.crash, StepFailedError),  # died without answering
    ],
)
def test_failures_without_a_code_are_reported_and_the_child_is_reaped(
    target: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        run_isolated(target, None)

    assert multiprocessing.active_children() == []


# --- a child is always stopped ---------------------------------------------------------------


def test_a_time_limit_kills_the_child(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"

    started = time.monotonic()
    with pytest.raises(StepTimeoutError):
        run_isolated(targets.sleep_forever, pid_file, timeout_seconds=1)

    child, _ = pids(pid_file)
    assert gone(child)
    assert time.monotonic() - started < 3


class _RenewalFails(MemoryPermitStore):
    """After admission the holder cannot renew: "lost" (the store says the lease is gone),
    "down" (unreachable: its renewals and its release fail, other processes still reach it)
    or "hangs" (its renewals and its release never answer, as a host that cannot be resolved).
    """

    def __init__(self, how: str) -> None:
        super().__init__()
        self.how = how
        self.unblock = threading.Event()

    def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
        if self.how == "hangs":
            self.unblock.wait(30)
        if self.how in ("down", "hangs"):
            raise PermitStoreError("TimeoutError")
        return False

    def release(self, kind: Any, token: str) -> None:
        if self.how in ("down", "hangs") and token != "other":
            if self.how == "hangs":
                self.unblock.wait(30)
            raise PermitStoreError("TimeoutError")
        super().release(kind, token)


@pytest.mark.parametrize(
    ("how", "revoked_after"),
    [("lost", LEASE / 3), ("down", LEASE - LEASE / 3), ("hangs", LEASE - LEASE / 3)],
)
def test_a_revoked_slot_kills_the_child_before_another_process_can_take_the_slot(
    tmp_path: Path, how: str, revoked_after: float
) -> None:
    store = _RenewalFails(how)
    admission = Admission(make_settings(admission_lease_seconds=LEASE), store)
    taken_by_other: list[float] = []
    stop_other = threading.Event()

    def another_process() -> None:  # tries to take the slot all the time
        while not stop_other.is_set():
            if store.acquire("upload", "other", capacity=1, lease_seconds=LEASE):
                taken_by_other.append(time.monotonic())
                return
            time.sleep(0.01)

    def upload() -> None:
        with admission.hold("upload"):
            run_isolated(targets.sleep_forever, tmp_path / "pids")

    started = time.monotonic()
    step = Watch(tmp_path / "pids", upload).start()
    pids(tmp_path / "pids")  # the step holds the slot and its child runs
    other = threading.Thread(target=another_process)
    other.start()
    step.join()
    other.join(LEASE + 5)
    stop_other.set()
    store.unblock.set()

    assert isinstance(step.error, ServerBusyError)
    assert step.child_gone_when_it_ended  # killed and exited before the error surfaced
    # The step ends once its child is gone (plus, at most, the bounded wait for the release).
    assert revoked_after - 0.2 < step.ended_at - started < revoked_after + 1.5
    assert taken_by_other
    assert taken_by_other[0] > step.ended_at  # the slot changed hands after the child was gone
    if how in ("down", "hangs"):  # and not before the unconfirmed lease ran out
        assert taken_by_other[0] - started >= LEASE - 0.1


class _Cancelled:
    code = "JOB_CANCELLED"
    message = "The job was cancelled."


def test_a_cancelled_job_kills_its_child(tmp_path: Path) -> None:
    def stop() -> Any:
        return _Cancelled()  # cancelled while the step runs (checked every 2 seconds)

    def job() -> None:
        with waiting_as_job(600, stop):
            run_isolated(targets.sleep_forever, tmp_path / "pids")

    step = Watch(tmp_path / "pids", job).start()
    step.join()

    assert isinstance(step.error, AdmissionInterruptedError)
    assert step.error.code == "JOB_CANCELLED"
    assert step.child_gone_when_it_ended


def test_an_error_in_the_waiting_thread_kills_the_child(tmp_path: Path) -> None:
    def stop() -> None:
        raise ConnectionError("the database is down")  # the job's cancellation check fails

    def job() -> None:
        with waiting_as_job(600, stop):
            run_isolated(targets.sleep_forever, tmp_path / "pids")

    step = Watch(tmp_path / "pids", job).start()
    step.join()

    assert isinstance(step.error, ConnectionError)
    assert step.child_gone_when_it_ended


def test_a_child_dies_with_the_process_that_started_it(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    # An API or worker process in miniature: this interpreter running a fixed script.
    parent = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", PARENT, str(pid_file)], cwd=BACKEND_DIR
    )
    try:
        child, fork_server = pids(pid_file)
        assert not gone(child)
        assert not gone(fork_server)
        time.sleep(0.5)  # well past the child's setup: it has let go of the alive pipe

        os.kill(parent.pid, signal.SIGKILL)  # no cleanup code runs
        parent.wait(10)

        assert wait_until(lambda: gone(fork_server), 5)  # no client left: it exits
        assert wait_until(lambda: gone(child), 5)  # and the kernel kills its child
    finally:
        if parent.poll() is None:
            parent.kill()


def test_the_fork_server_preloads_no_duckdb() -> None:
    # DuckDB reserves about 170 MB of address space; preloaded, RLIMIT_DATA would count it
    # against every training (ML_MAX_MEMORY_MB). Query children import it themselves.
    server: Any = forkserver._forkserver  # CPython's fork server (its preload list)
    preloaded = server._preload_modules
    probe = "import sys; [__import__(m) for m in sys.argv[1:]]; print('duckdb' in sys.modules)"
    loaded = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", probe, *preloaded], cwd=BACKEND_DIR, capture_output=True, text=True
    )

    assert "app.services.ml.isolation" in preloaded
    assert loaded.stdout.strip() == "False", loaded.stderr[-500:]


# --- the answer: a stalled partial transfer cannot hold the supervisor -----------------------


def _stalled_child(pid_file: Path) -> tuple[Any, Any]:
    """A child that has written the start of an answer and then hangs, pipe open."""
    receiver, sender = isolation._CONTEXT.Pipe(duplex=False)
    process = isolation._CONTEXT.Process(
        target=targets.partial_answer, args=((sender, pid_file),), daemon=True
    )
    process.start()
    sender.close()
    pids(pid_file)  # the partial answer is in the pipe
    return process, receiver


@pytest.mark.parametrize("stop", ["time limit", "revoked slot", "cancelled job"])
def test_a_stalled_partial_answer_cannot_hold_the_supervisor(tmp_path: Path, stop: str) -> None:
    process, receiver = _stalled_child(tmp_path / "pids")
    child, _ = pids(tmp_path / "pids")
    permit = Permit("query") if stop == "revoked slot" else None
    outcome: list[Any] = []
    threads_before = threading.active_count()

    def supervise() -> None:
        try:
            if stop == "cancelled job":
                with waiting_as_job(600, _Cancelled):
                    isolation._receive(process, receiver, None, None, MIB * 64)
            else:
                timeout = 1.0 if stop == "time limit" else None
                isolation._receive(process, receiver, timeout, permit, MIB * 64)
        except BaseException as exc:  # collected for the assertions
            outcome.append(exc)

    started = time.monotonic()
    supervisor = threading.Thread(target=supervise)
    supervisor.start()
    if permit is not None:
        threading.Timer(0.5, permit.revoke, args=("lost",)).start()
    supervisor.join(10)
    elapsed = time.monotonic() - started
    alive = supervisor.is_alive()
    if alive:  # the regression this test exists for: free the thread, then fail
        process.kill()
        supervisor.join(10)
    receiver.close()

    assert not alive, "the supervisor was blocked by the half-sent answer"
    expected = {"time limit": isolation.StepTimeoutError, "revoked slot": ServerBusyError,
                "cancelled job": AdmissionInterruptedError}[stop]  # fmt: skip
    assert isinstance(outcome[0], expected), outcome
    assert elapsed < {"time limit": 2.0, "revoked slot": 1.5, "cancelled job": 3.0}[stop]
    assert process.exitcode == -signal.SIGKILL  # killed, and reaped (the exit code is known)
    assert gone(child)
    assert wait_until(lambda: threading.active_count() <= threads_before, 5)  # nothing left
    process.close()


def test_an_answer_over_its_cap_is_refused_unread() -> None:
    with pytest.raises(StepAnswerTooLargeError):
        run_isolated(targets.sized_answer, 2 * MIB, max_answer_bytes=MIB)

    assert multiprocessing.active_children() == []


def test_a_large_answer_arrives_whole() -> None:
    answer = run_isolated(targets.sized_answer, 20 * MIB)

    assert len(answer) == 20 * MIB


def test_receiving_an_answer_holds_it_once_plus_what_it_becomes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    size = 32 * MIB
    tracemalloc.start()
    try:
        with caplog.at_level(logging.INFO):
            answer = run_isolated(targets.sized_answer, size)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(answer) == size
    # The buffer (N) and the bytes object unpickled from it (N): no copy on the way and no
    # buffer grown in steps (each step would hold the old and the new one at once).
    assert peak < 2.2 * size, f"{peak / MIB:.1f} MiB for a {size // MIB} MiB answer"
    [record] = [r for r in caplog.records if r.getMessage() == "isolated_answer_received"]
    assert size < record.answer_bytes < size + 1024  # type: ignore[attr-defined]


# --- an optional memory limit, on top of what the child starts with ----------------------------


def test_a_memory_limit_counts_from_the_childs_starting_size() -> None:
    assert run_isolated(targets.allocate, 16, memory_mb=64) == 16 * MIB  # within the limit
    with pytest.raises(StepMemoryError):
        run_isolated(targets.allocate, 256, memory_mb=64)

    assert multiprocessing.active_children() == []
