"""Module-level training targets for the process-isolation tests (the child imports them)."""

import os
import time

import numpy as np

from app.services.ml.errors import MLDataError
from app.services.ml.training import TrainingJob, TrainingOutcome


def slow(job: TrainingJob) -> TrainingOutcome:
    time.sleep(60)
    raise AssertionError("unreachable")


def memory_hog(job: TrainingJob) -> TrainingOutcome:
    blocks = [np.ones(64 * 1024 * 1024, dtype=np.uint8) for _ in range(64)]  # 4 GiB
    raise AssertionError(f"unreachable {len(blocks)}")


def raises(job: TrainingJob) -> TrainingOutcome:
    raise ValueError("internal detail /etc/passwd")


def data_error(job: TrainingJob) -> TrainingOutcome:
    raise MLDataError("Only one class.", code="ML_SINGLE_CLASS")


def crash(job: TrainingJob) -> TrainingOutcome:
    os._exit(3)
