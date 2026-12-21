"""Where training runs: in a separate, killable process (default) or inline (tests).

Everything that holds the training data runs in the child: reading the target and feature
columns from the version's Parquet copy (downloaded by the parent into its temporary
directory), preparation and the fits. The parent only downloads, saves the model and talks
to MLflow and the database. ``ProcessRunner`` (app/core/isolation.py) enforces what a
synchronous API cannot enforce otherwise:

* **time**: the parent waits at most ML_TRAIN_TIMEOUT_SECONDS for the result, then kills
  the child (scikit-learn fits cannot be interrupted from inside);
* **memory**: the child sets ``RLIMIT_DATA`` to ML_MAX_MEMORY_MB before reading the data,
  so an oversized fit raises ``MemoryError`` in the child instead of exhausting the host;
* **admission**: a revoked training slot, a cancelled job or a job past its deadline kills
  the child at once.

The child is forked from a ``forkserver`` that preloads this module, so it starts without
the API's threads or connections and with scikit-learn already loaded (the memory limit must
be applied *after* native libraries are mapped). It never touches the network, the database
or storage, and it reports failures as error codes, never tracebacks. The same runner is
used inside the Celery worker (ml jobs), with the same limits; the worker's image puts /app
on PYTHONPATH so the child can import app.*.
"""

import logging
import resource
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import pandas as pd
import pyarrow.parquet as pq
from threadpoolctl import threadpool_limits

from app.core.isolation import (
    MIB,
    StepAnswerTooLargeError,
    StepFailedError,
    StepMemoryError,
    StepTimeoutError,
    run_isolated,
)
from app.services.analysis.errors import DatasetDataUnavailableError
from app.services.ml.errors import (
    MLResourceLimitError,
    MLTrainingFailedError,
    MLTrainingTimeoutError,
)
from app.services.ml.plan import MLPlan
from app.services.ml.preparation import FeatureSpec, PrepLimits, prepare
from app.services.ml.results import MLWarning
from app.services.ml.training import TrainingJob, TrainingOutcome, train_candidates

logger = logging.getLogger(__name__)

SIGNATURE_ROWS = 20  # prepared rows sent back for the model's input signature


@dataclass(frozen=True)
class TrainingTask:
    parquet_path: Path  # the version's Parquet copy, in the parent's temporary directory
    plan: MLPlan
    specs: list[FeatureSpec]
    limits: PrepLimits
    seed: int
    threads: int


@dataclass
class TrainingReport:
    outcome: TrainingOutcome
    sample: pd.DataFrame  # the first prepared feature rows (the model signature)
    rows_total: int
    rows_used: int
    rows_dropped: int
    class_counts: dict[str, int] | None
    warnings: list[MLWarning]  # from preparation; the outcome has its own


def train_from_file(task: TrainingTask) -> TrainingReport:
    """Read the columns, prepare and train: every step that holds the data."""
    columns = [task.plan.target_column, *task.plan.feature_columns]
    try:
        table = pq.read_table(task.parquet_path, columns=columns)
    except (OSError, KeyError, ValueError) as exc:
        logger.error("parquet_read_failed", extra={"error_type": type(exc).__name__})
        raise DatasetDataUnavailableError() from exc
    frame: pd.DataFrame = table.to_pandas()
    del table
    prepared = prepare(frame, task.plan, task.specs, task.limits)
    del frame
    outcome = train_candidates(
        TrainingJob(
            plan=task.plan,
            features=prepared.features,
            target=prepared.target,
            specs=task.specs,
            seed=task.seed,
            threads=task.threads,
        )
    )
    return TrainingReport(
        outcome=outcome,
        sample=prepared.features.head(SIGNATURE_ROWS),
        rows_total=prepared.rows_total,
        rows_used=len(prepared.target),
        rows_dropped=prepared.rows_dropped,
        class_counts=prepared.class_counts,
        warnings=prepared.warnings,
    )


class TrainingRunner(Protocol):
    def __call__(self, task: TrainingTask) -> TrainingReport: ...


class InlineRunner:
    """Runs in the calling process: no hard timeout or memory limit (tests, tools)."""

    def __call__(self, task: TrainingTask) -> TrainingReport:
        return train_from_file(task)


@dataclass(frozen=True)
class _Limited:
    target: Callable[[TrainingTask], TrainingReport]
    task: TrainingTask
    memory_bytes: int


def _limited(limited: _Limited) -> TrainingReport:  # pragma: no cover - runs in the child
    # Native thread pools (OpenBLAS/OpenMP) size themselves to the host's CPUs and allocate
    # per-thread buffers; cap them *before* the memory limit applies.
    with threadpool_limits(limits=limited.task.threads):
        resource.setrlimit(resource.RLIMIT_DATA, (limited.memory_bytes, limited.memory_bytes))
        return limited.target(limited.task)


class ProcessRunner:
    def __init__(
        self,
        *,
        timeout_seconds: float,
        memory_mb: int,
        max_model_mb: int = 50,
        target: Callable[[TrainingTask], TrainingReport] = train_from_file,
    ) -> None:
        # ``target`` must be a module-level function (the child imports it by name).
        self._timeout = timeout_seconds
        self._memory_bytes = memory_mb * MIB
        # The answer carries the fitted pipeline: refused unread when it is far larger than a
        # saved model may be (ML_MAX_MODEL_MB is checked again, exactly, once it is saved).
        self._max_answer_bytes = (4 * max_model_mb + 64) * MIB
        self._target = target

    def __call__(self, task: TrainingTask) -> TrainingReport:
        try:
            return run_isolated(
                _limited,
                _Limited(self._target, task, self._memory_bytes),
                timeout_seconds=self._timeout,
                max_answer_bytes=self._max_answer_bytes,
            )
        except StepTimeoutError:
            logger.warning("ml_training_timeout", extra={"timeout_seconds": self._timeout})
            raise MLTrainingTimeoutError() from None
        except StepMemoryError:
            raise MLResourceLimitError(
                "Training needed more memory than ML_MAX_MEMORY_MB allows.", code="ML_MEMORY_LIMIT"
            ) from None
        except StepAnswerTooLargeError:
            raise MLResourceLimitError(
                "The trained model is larger than ML_MAX_MODEL_MB allows.",
                code="ML_MODEL_TOO_LARGE",
            ) from None
        except StepFailedError:
            raise MLTrainingFailedError() from None
