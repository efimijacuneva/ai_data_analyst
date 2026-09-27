"""Where training runs: in a separate, killable process (default) or inline (tests).

``ProcessRunner`` enforces the limits a synchronous API cannot enforce otherwise:

* **time**: the parent waits at most ML_TRAIN_TIMEOUT_SECONDS for the result, then
  kills the child (scikit-learn fits cannot be interrupted from inside);
* **memory**: the child sets ``RLIMIT_DATA`` to ML_MAX_MEMORY_MB before training, so an
  oversized fit raises ``MemoryError`` in the child instead of exhausting the host.

The child is forked from a ``forkserver`` that preloads the training module, so it
starts without the API's threads or connections and with scikit-learn already loaded
(the memory limit must be applied *after* native libraries are mapped). Parent and
child exchange only our own objects over a private pipe; the child never touches the
network, the database or storage, and it reports failures as error codes, never
tracebacks. The same runner is used inside the Celery worker (ml jobs), with the same
limits; the worker's image puts /app on PYTHONPATH so the child can import app.*.
"""

import logging
import multiprocessing
import resource
from collections.abc import Callable
from multiprocessing.connection import Connection
from typing import Any, Protocol

from threadpoolctl import threadpool_limits

from app.services.ml.errors import (
    MLDataError,
    MLResourceLimitError,
    MLTrainingFailedError,
    MLTrainingTimeoutError,
)
from app.services.ml.training import TrainingJob, TrainingOutcome, train_candidates

logger = logging.getLogger(__name__)

_CONTEXT = multiprocessing.get_context("forkserver")
_CONTEXT.set_forkserver_preload(["app.services.ml.training"])
_EXIT_GRACE_SECONDS = 5


class TrainingRunner(Protocol):
    def __call__(self, job: TrainingJob) -> TrainingOutcome: ...


class InlineRunner:
    """Runs in the calling process: no hard timeout or memory limit (tests, tools)."""

    def __call__(self, job: TrainingJob) -> TrainingOutcome:
        return train_candidates(job)


class ProcessRunner:
    def __init__(
        self,
        *,
        timeout_seconds: float,
        memory_mb: int,
        target: Callable[[TrainingJob], TrainingOutcome] = train_candidates,
    ) -> None:
        # ``target`` must be a module-level function (the child imports it by name).
        self._timeout = timeout_seconds
        self._memory_bytes = memory_mb * 1024 * 1024
        self._target = target

    def __call__(self, job: TrainingJob) -> TrainingOutcome:
        receiver, sender = _CONTEXT.Pipe(duplex=False)
        process = _CONTEXT.Process(
            target=_child, args=(self._target, job, self._memory_bytes, sender), daemon=True
        )
        process.start()
        sender.close()
        try:
            if not receiver.poll(self._timeout):
                logger.warning("ml_training_timeout", extra={"timeout_seconds": self._timeout})
                raise MLTrainingTimeoutError()
            try:
                message = receiver.recv()
            except EOFError:
                # The child died without answering (e.g. killed by the kernel for memory).
                logger.error("ml_training_process_died", extra={"exit_code": process.exitcode})
                raise MLTrainingFailedError() from None
        finally:
            receiver.close()
            if process.is_alive():
                process.kill()
            process.join(_EXIT_GRACE_SECONDS)
        return _unwrap(message)


def _unwrap(message: tuple[Any, ...]) -> TrainingOutcome:
    kind = message[0]
    if kind == "ok":
        outcome: TrainingOutcome = message[1]
        return outcome
    if kind == "data":
        raise MLDataError(message[2], code=message[1])
    if kind == "memory":
        raise MLResourceLimitError(
            "Training needed more memory than ML_MAX_MEMORY_MB allows.", code="ML_MEMORY_LIMIT"
        )
    logger.error("ml_training_failed", extra={"error_type": message[1]})
    raise MLTrainingFailedError()


def _child(  # pragma: no cover
    target: Callable[[TrainingJob], TrainingOutcome],
    job: TrainingJob,
    memory_bytes: int,
    sender: Connection,
) -> None:
    # Runs in the forked child; exercised by the process tests, but coverage is only
    # collected in the parent. Everything it calls is covered by the inline tests.
    try:
        # Native thread pools (OpenBLAS/OpenMP) size themselves to the host's CPUs and
        # allocate per-thread buffers; cap them *before* the memory limit applies.
        with threadpool_limits(limits=job.threads):
            resource.setrlimit(resource.RLIMIT_DATA, (memory_bytes, memory_bytes))
            outcome = target(job)
        sender.send(("ok", outcome))
    except MemoryError:
        sender.send(("memory",))
    except MLDataError as exc:
        sender.send(("data", exc.code, exc.message))
    except Exception as exc:  # reported as a type name only; no traceback leaves the child
        sender.send(("error", type(exc).__name__))
    finally:
        sender.close()
