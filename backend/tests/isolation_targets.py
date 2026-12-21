"""Module-level targets for the child-process tests (the child imports them by name)."""

import os
import resource
import struct
import threading
import time
from pathlib import Path
from typing import Any

from app.core.admission import ServerBusyError
from app.core.errors import BadRequestError


def echo(value: Any) -> Any:
    return value


def sleep_forever(pid_file: Path) -> None:
    """Report this child's pid and its parent's (the fork server), then never finish."""
    pid_file.write_text(f"{os.getpid()} {os.getppid()}")
    while True:
        time.sleep(1)


def busy(_: object) -> None:
    raise ServerBusyError("upload")


def bad_request(_: object) -> None:
    raise BadRequestError("Row 3 is invalid.", code="X_INVALID_ROW", details={"row": 3})


def internal(_: object) -> None:
    raise ValueError("internal detail /etc/passwd")


def exhaust_memory(_: object) -> None:
    limit = 256 * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
    blocks = [bytearray(64 * 1024 * 1024) for _ in range(16)]
    raise AssertionError(f"unreachable {len(blocks)}")


def unpicklable(_: object) -> Any:
    return threading.Lock()


def crash(_: object) -> None:
    os._exit(3)


def partial_answer(args: tuple[Any, Path]) -> None:
    """Write the start of an answer (its length and a little of it) to the pipe, then stall."""
    sender, pid_file = args
    os.write(sender.fileno(), struct.pack("!i", 1_000_000) + b"x" * 1_000)
    pid_file.write_text(f"{os.getpid()} {os.getppid()}")
    while True:
        time.sleep(1)


def sized_answer(size: int) -> bytes:
    return b"x" * size


def allocate(megabytes: int) -> int:
    block = bytearray(megabytes * 1024 * 1024)
    return len(block)
