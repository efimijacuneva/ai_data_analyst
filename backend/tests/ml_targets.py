"""Module-level targets for the process-isolation tests (the child imports them by name)."""

import os
import time

import numpy as np

from app.services.ml.errors import MLDataError
from app.services.ml.isolation import TrainingReport, TrainingTask


def slow(task: TrainingTask) -> TrainingReport:
    time.sleep(60)
    raise AssertionError("unreachable")


def memory_hog(task: TrainingTask) -> TrainingReport:
    blocks = [np.ones(64 * 1024 * 1024, dtype=np.uint8) for _ in range(64)]  # 4 GiB
    raise AssertionError(f"unreachable {len(blocks)}")


def raises(task: TrainingTask) -> TrainingReport:
    raise ValueError("internal detail /etc/passwd")


def data_error(task: TrainingTask) -> TrainingReport:
    raise MLDataError("Only one class.", code="ML_SINGLE_CLASS")


def crash(task: TrainingTask) -> TrainingReport:
    os._exit(3)


def huge_answer(task: TrainingTask) -> TrainingReport:
    return b"x" * (80 * 1024 * 1024)  # type: ignore[return-value]  # an oversized answer
