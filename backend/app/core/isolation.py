"""Heavy steps in a separate process that can always be stopped.

Training, upload processing and analytical queries run their memory-heavy part in a child
process (ML_ISOLATION / DATA_ISOLATION = "process"; required in production):

* **revoked slot**: while the step runs under an admission slot (app/core/admission.py), the
  parent checks the slot every 50 ms. Once it is revoked, the parent kills the child with
  SIGKILL, which no native code can ignore or delay, and the step counts as stopped only once
  the child has exited;
* **job stopped**: inside a job, a cancellation or the job's deadline kills the child too
  (checked every 2 seconds);
* **time**: an optional hard limit (training: ML_TRAIN_TIMEOUT_SECONDS);
* **memory**: an optional limit on the address space the child may add to what it starts
  with (``RLIMIT_DATA``; uploads and queries, off by default); training sets its own. A
  ``MemoryError`` comes back as ``StepMemoryError``;
* **the answer**: the parent reads it from the pipe itself, only the bytes that have arrived
  (``select`` with a 50 ms timeout, then one non-blocking read), and checks the slot, the
  job and the time limit between reads. A child that sends part of its answer and stalls is
  killed like any other; an answer announced larger than its cap is refused before it is
  read. Once its length is known the answer gets one buffer of exactly that size, filled in
  place and unpickled from a view of it: receiving N bytes holds N bytes, and the parent's
  peak is those N bytes plus the objects they become (``isolated_answer_received`` logs N);
* **no orphans**: the child is forked from a ``forkserver`` and asks the kernel to kill it
  when the fork server exits. The fork server exits once every holder of its "alive" pipe has
  closed it: the process that started it and every child, which inherit a copy. The child
  closes its copy only after that request, so when the API or worker process dies, the fork
  server exits and the kernel kills the child.

The fork server preloads the heavy modules, so a child starts in milliseconds, without the
parent's threads or connections, and logs in the parent's format and context. Parent and
child exchange only our own objects over a private pipe; the child never touches the
network, the database or storage (it reads and writes files in the parent's temporary
directory). Errors with a code (``AppError``) come back as the same exception; anything else
as its type name only, never a message or traceback.
"""

import ctypes
import logging
import multiprocessing
import os
import resource
import select
import signal
import struct
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from multiprocessing import forkserver
from multiprocessing.connection import Connection
from multiprocessing.reduction import ForkingPickler
from pathlib import Path
from typing import Any

from app.core.admission import (
    AdmissionInterruptedError,
    Permit,
    ServerBusyError,
    current_permit,
    job_stop_check,
    raise_if_stopping,
)
from app.core.errors import AppError
from app.core.logging import bind_context, configure_logging, current_context, logging_setup

logger = logging.getLogger(__name__)

_CONTEXT = multiprocessing.get_context("forkserver")
# DuckDB is not preloaded: it reserves about 170 MB of address space, which RLIMIT_DATA would
# count against every training (ML_MAX_MEMORY_MB). A query's child imports it (about 75 ms).
_CONTEXT.set_forkserver_preload(["app.services.ml.isolation", "app.services.data.processing"])
_POLL_SECONDS = 0.05  # how often the parent checks the slot while the child works
_STOP_CHECK_SECONDS = 2.0  # a job's stop check reads the database
_EXIT_GRACE_SECONDS = 5.0
_PR_SET_PDEATHSIG = 1
MIB = 1024 * 1024
DEFAULT_MAX_ANSWER_BYTES = 64 * MIB
_READ_CHUNK = MIB


class StepTimeoutError(Exception):
    """The step ran past its time limit; the child was killed."""


class StepMemoryError(Exception):
    """The step needed more memory than its limit allows."""


class StepFailedError(Exception):
    """The step failed without an error code, or the child died without answering."""


class StepDiedError(StepFailedError):
    """The child died without (completely) answering: killed, crashed, or aborted in native
    code. Under a memory limit, native code (Arrow, DuckDB) that cannot allocate aborts the
    process instead of raising ``MemoryError``: callers with a limit report it as such."""

    def __init__(self, exit_code: int | None) -> None:
        super().__init__(f"the child process died (exit code {exit_code})")
        self.exit_code = exit_code


class StepAnswerTooLargeError(StepFailedError):
    """The child's answer was announced larger than the step allows; it was not read."""


def run_isolated[T](
    target: Callable[[Any], T],
    task: Any,
    *,
    timeout_seconds: float | None = None,
    memory_mb: int | None = None,
    max_answer_bytes: int = DEFAULT_MAX_ANSWER_BYTES,
) -> T:
    """``target(task)`` in a child process. ``target`` must be a module-level function.

    ``memory_mb``: the address space the child may add to what it starts with (None: no
    limit). ``max_answer_bytes``: the largest answer accepted.
    """
    permit = current_permit()
    # While the step runs, the permit counts it as running: a revocation is reported as
    # stopped only once the child has exited.
    step: AbstractContextManager[Any] = permit.step() if permit is not None else nullcontext()
    with step:
        receiver, sender = _CONTEXT.Pipe(duplex=False)
        process = _CONTEXT.Process(
            target=_child,
            args=(target, task, memory_mb, logging_setup(), current_context(), sender),
            daemon=True,
        )
        process.start()
        sender.close()
        answered = False
        try:
            message = _receive(process, receiver, timeout_seconds, permit, max_answer_bytes)
            answered = True
        finally:
            receiver.close()
            # Normally the child exits by itself once it has answered; otherwise kill it now.
            _stop(process, _EXIT_GRACE_SECONDS if answered else 0)
            process.close()
    result: T = _unwrap(message)
    return result


def start_fork_server() -> None:
    """Start the fork server now, at process start-up, and wait until it is ready.

    It preloads the heavy modules, which takes seconds; the first step must not wait for that
    while it holds a slot, whose lease runs in the meantime. Starting one empty child returns
    only once the fork server has finished preloading.
    """
    process = _CONTEXT.Process(target=_ready, daemon=True)
    process.start()
    process.join()
    process.close()


def _ready() -> None:  # pragma: no cover - runs in the child
    """Does nothing: that it started shows the fork server is up."""


class _Answer:
    """The child's answer, read as it arrives and never with a call that can block.

    Same framing as ``Connection.send``: a 4-byte length (or -1 and an 8-byte length), then
    the pickled message. The header is read on its own; the payload then goes straight into a
    buffer of its announced size (``os.readv`` into a view of it), so nothing is copied or
    grown on the way.
    """

    def __init__(self, receiver: Connection, max_bytes: int) -> None:
        self._fd = receiver.fileno()
        self._max = max_bytes
        self._header = bytearray()
        self._payload: memoryview | None = None
        self._filled = 0

    @property
    def size(self) -> int:
        return 0 if self._payload is None else len(self._payload)

    def read(self, timeout: float) -> memoryview | None:
        """Take what has arrived within ``timeout``; the payload once all of it is there.

        EOFError: the child closed the pipe (exited) before the answer was complete.
        StepAnswerTooLargeError: the announced length is over the cap.
        """
        ready, _, _ = select.select([self._fd], [], [], max(timeout, 0.0))
        if not ready:
            return None
        if self._payload is None:
            chunk = os.read(self._fd, self._header_size() - len(self._header))  # returns at once
            if not chunk:
                raise EOFError
            self._header += chunk
            if len(self._header) < self._header_size():
                return None
            if len(self._header) == 4:
                (size,) = struct.unpack("!i", self._header)
            else:  # -1, then the 8-byte length
                (size,) = struct.unpack("!Q", self._header[4:])
            if size > self._max:
                raise StepAnswerTooLargeError(f"{size} bytes")
            self._payload = memoryview(bytearray(size))
            return self._payload if size == 0 else None
        read = os.readv(self._fd, [self._payload[self._filled : self._filled + _READ_CHUNK]])
        if read == 0:
            raise EOFError
        self._filled += read
        return self._payload if self._filled == len(self._payload) else None

    def _header_size(self) -> int:
        if len(self._header) < 4:
            return 4
        return 12 if struct.unpack("!i", self._header[:4])[0] == -1 else 4


def _receive(
    process: Any,
    receiver: Connection,
    timeout_seconds: float | None,
    permit: Permit | None,
    max_answer_bytes: int,
) -> tuple[Any, ...]:
    started = time.monotonic()
    deadline = None if timeout_seconds is None else started + timeout_seconds
    stop = job_stop_check()
    next_stop_check = started + _STOP_CHECK_SECONDS
    answer = _Answer(receiver, max_answer_bytes)
    wait = 0.0
    while True:
        try:
            payload = answer.read(wait)
        except EOFError:
            # The child died without (completely) answering, e.g. killed by the kernel.
            _stop(process, _EXIT_GRACE_SECONDS)
            logger.error("isolated_step_died", extra={"exit_code": process.exitcode})
            raise StepDiedError(process.exitcode) from None
        except StepAnswerTooLargeError as exc:
            _stop(process, 0)
            logger.error("isolated_answer_too_large", extra={"size": str(exc)})
            raise
        if payload is not None:
            message: tuple[Any, ...] = ForkingPickler.loads(payload)  # from the buffer itself
            logger.info(
                "isolated_answer_received",
                extra={
                    "answer_bytes": answer.size,
                    "seconds": round(time.monotonic() - started, 3),
                },
            )
            return message
        # Checked between reads, also while an answer is half-way through the pipe, and
        # before the first wait: a slot revoked while the child was starting stops it before
        # it does any work.
        now = time.monotonic()
        if permit is not None and permit.revoked:
            _stop(process, 0)
            raise ServerBusyError(permit.kind)
        if stop is not None and now >= next_stop_check:
            next_stop_check = now + _STOP_CHECK_SECONDS
            try:
                raise_if_stopping(stop)
            except AdmissionInterruptedError:
                _stop(process, 0)
                raise
        if deadline is not None and now >= deadline:
            _stop(process, 0)
            raise StepTimeoutError()
        wait = _POLL_SECONDS if deadline is None else min(_POLL_SECONDS, deadline - now)


def _stop(process: Any, grace: float) -> None:
    """Return once the child has exited, killing it if it has not within ``grace`` seconds."""
    process.join(grace)
    warned = False
    while process.exitcode is None:
        process.kill()
        process.join(_EXIT_GRACE_SECONDS)
        if process.exitcode is None and not warned:
            warned = True
            logger.critical("isolated_step_not_stopped", extra={"pid": process.pid})


def _unwrap(message: tuple[Any, ...]) -> Any:
    kind = message[0]
    if kind == "ok":
        return message[1]
    if kind == "app" and issubclass(message[1], AppError):
        # Rebuilt without __init__ (subclasses take different arguments): same type, code,
        # message, details and headers as in the child.
        error = message[1].__new__(message[1])
        error.args = message[2]
        error.__dict__.update(message[3])
        raise error
    if kind == "memory":
        raise StepMemoryError()
    logger.error("isolated_step_failed", extra={"error_type": message[-1]})
    raise StepFailedError(message[-1])


def _child(  # pragma: no cover - runs in the child; exercised by the process tests
    target: Callable[[Any], Any],
    task: Any,
    memory_mb: int | None,
    log_setup: Any,
    log_context: dict[str, str],
    sender: Connection,
) -> None:
    try:
        _die_with_parent()
        if log_setup is not None:
            configure_logging(*log_setup)
        if memory_mb is not None:
            _limit_memory(memory_mb)
        with bind_context(**log_context):
            result = target(task)
        _send(sender, ("ok", result))
    except MemoryError:
        _send(sender, ("memory",))
    except AppError as exc:
        _send(sender, ("app", type(exc), exc.args, vars(exc)))
    except Exception as exc:  # its type name only: no message or traceback leaves the child
        _send(sender, ("error", type(exc).__name__))
    finally:
        sender.close()


def _send(sender: Connection, message: tuple[Any, ...]) -> None:  # pragma: no cover
    try:
        sender.send(message)
    except Exception as exc:  # e.g. a result that cannot be pickled: nothing was sent yet
        sender.send(("error", type(exc).__name__))


def _limit_memory(memory_mb: int) -> None:  # pragma: no cover - runs in the child
    """Allow ``memory_mb`` of address space on top of what the child starts with.

    The child inherits the fork server's preloaded libraries, which count towards
    ``RLIMIT_DATA``; the limit is meant for the step's own data, so it starts from there.
    """
    status = Path("/proc/self/status").read_text(encoding="ascii").splitlines()
    start_kb = next(int(line.split()[1]) for line in status if line.startswith("VmData:"))
    limit = start_kb * 1024 + memory_mb * MIB
    resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))


def _die_with_parent() -> None:  # pragma: no cover - runs in the child
    """Have the kernel kill this process once the process that started it has died."""
    parent = os.getppid()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
    if os.getppid() != parent:  # the fork server exited before the request took effect
        os._exit(1)
    server: Any = getattr(forkserver, "_forkserver", None)
    alive = getattr(server, "_forkserver_alive_fd", None)
    if alive is not None:
        os.close(alive)
        server._forkserver_alive_fd = None
