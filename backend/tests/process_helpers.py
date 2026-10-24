"""Helpers for tests with real child processes: is a process gone, which pids, timing."""

import threading
import time
from collections.abc import Callable
from pathlib import Path


def gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def pids(pid_file: Path) -> tuple[int, int]:
    assert wait_until(lambda: pid_file.exists() and " " in pid_file.read_text(), 20)
    child, parent = pid_file.read_text().split()
    return int(child), int(parent)


class Watch:
    """Runs a step in a thread; records when it ended and the child's pid."""

    def __init__(self, pid_file: Path, work: Callable[[], None]) -> None:
        self.pid_file = pid_file
        self.error: BaseException | None = None
        self.ended_at = 0.0
        self.child_gone_when_it_ended = False
        self._thread = threading.Thread(target=self._run, args=(work,))

    def _run(self, work: Callable[[], None]) -> None:
        try:
            work()
        except BaseException as exc:  # collected for the assertions
            self.error = exc
        self.ended_at = time.monotonic()
        child, _ = pids(self.pid_file)
        self.child_gone_when_it_ended = gone(child)

    def start(self) -> "Watch":
        self._thread.start()
        return self

    def join(self) -> None:
        self._thread.join(30)
        assert not self._thread.is_alive()
