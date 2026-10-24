"""Test helpers for the ML engine: deterministic synthetic data and a fake tracker.

The synthetic datasets have a known signal (so trained models beat the baseline),
missing values in several feature types, and a fixed seed.
"""

import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.services.ml.errors import MLTrackingUnavailableError
from app.services.ml.isolation import TrainingTask
from app.services.ml.plan import MLPlan
from app.services.ml.preparation import FeatureSpec, PrepLimits, feature_specs, prepare
from app.services.ml.results import MLTrainingResult
from app.services.ml.tracking import TrackedRun, TrackingRequest
from app.services.ml.training import TrainingJob
from app.services.ml.validation import MLColumn

LIMITS = PrepLimits(
    min_rows=50, max_classes=20, min_class_rows=10, max_categories=50, max_matrix_cells=20_000_000
)
COLUMNS = {
    "age": MLColumn("age", "double"),
    "income": MLColumn("income", "int64"),
    "segment": MLColumn("segment", "string"),
    "active": MLColumn("active", "bool"),
    "label": MLColumn("label", "string"),
    "spend": MLColumn("spend", "double"),
}


def synthetic_frame(rows: int = 400, seed: int = 7) -> pd.DataFrame:
    """Features with a real signal for both targets, plus missing values."""
    rng = np.random.default_rng(seed)
    age = rng.normal(40, 12, rows)
    income = rng.integers(20_000, 120_000, rows)
    segment = rng.choice(["a", "b", "c"], rows)
    active = rng.random(rows) > 0.5
    score = (age - 40) / 12 + (income - 70_000) / 30_000 + (segment == "a") * 1.5
    label = np.where(score + rng.normal(0, 0.5, rows) > 0.3, "yes", "no")
    spend = 50 + 0.8 * age + income / 2_000 + (segment == "b") * 20 + rng.normal(0, 5, rows)
    frame = pd.DataFrame(
        {
            "age": age.round(1),
            "income": income,
            "segment": segment.astype(object),
            "active": active,
            "label": label.astype(object),
            "spend": spend.round(2),
        }
    )
    frame.loc[frame.index % 17 == 0, "age"] = np.nan
    frame.loc[frame.index % 23 == 0, "segment"] = None
    return frame


def plan(task: str = "classification", **overrides: Any) -> MLPlan:
    base: dict[str, Any] = (
        {"task_type": "classification", "target_column": "label",
         "feature_columns": ["age", "income", "segment", "active"]}
        if task == "classification"
        else {"task_type": "regression", "target_column": "spend",
              "feature_columns": ["age", "income", "segment", "active"]}
    )  # fmt: skip
    return MLPlan.model_validate({**base, **overrides})


def job(
    ml_plan: MLPlan | None = None, frame: pd.DataFrame | None = None, seed: int = 42
) -> TrainingJob:
    ml_plan = ml_plan or plan()
    specs = specs_for(ml_plan)
    prepared = prepare(frame if frame is not None else synthetic_frame(), ml_plan, specs, LIMITS)
    return TrainingJob(ml_plan, prepared.features, prepared.target, specs, seed, 1)


def task(
    directory: Path, ml_plan: MLPlan | None = None, frame: pd.DataFrame | None = None
) -> TrainingTask:
    """A training task reading ``frame`` from a Parquet file, as the service writes it."""
    ml_plan = ml_plan or plan()
    path = directory / "data.parquet"
    (frame if frame is not None else synthetic_frame()).to_parquet(path, index=False)
    return TrainingTask(path, ml_plan, specs_for(ml_plan), LIMITS, seed=42, threads=1)


def specs_for(ml_plan: MLPlan) -> list[FeatureSpec]:
    return feature_specs(ml_plan, COLUMNS)


def synthetic_csv(rows: int = 400, seed: int = 7) -> bytes:
    return synthetic_frame(rows, seed).to_csv(index=False).encode()


class FakeTracker:
    """In-memory ExperimentTracker: keeps requests and copies of the model artifacts."""

    def __init__(self, *, fail_log: bool = False, fail_download: bool = False) -> None:
        self.requests: list[TrackingRequest] = []
        self.fail_log = fail_log
        self.fail_download = fail_download
        self.downloads = 0
        self._store = Path(tempfile.mkdtemp(prefix="fake-mlflow-"))

    def log_training(self, request: TrackingRequest) -> TrackedRun:
        if self.fail_log:
            raise MLTrackingUnavailableError()
        run_id = f"run{len(self.requests):04d}{int(time.time() * 1e6) % 10**8:08d}"
        shutil.copytree(request.model_dir, self._store / run_id / "model")
        self.requests.append(request)
        return TrackedRun(experiment_id="1", run_id=run_id)

    def download_model(self, run_id: str, destination: Path) -> Path:
        self.downloads += 1
        if self.fail_download:
            raise MLTrackingUnavailableError()
        target = destination / "model"
        shutil.copytree(self._store / run_id / "model", target)
        return target

    def artifact_dir(self, run_id: str) -> Path:
        return self._store / run_id / "model"


def training_result(task: str = "classification") -> MLTrainingResult:
    """A real training result (inline, synthetic data) shaped like MLService.train's."""
    import datetime as dt
    import uuid

    from app.services.ml.results import MLEvaluation, TrackingReference
    from app.services.ml.training import train_candidates
    from tests.agent_fakes import DATASET_ID, VERSION_ID

    ml_plan = plan(task)
    training_job = job(ml_plan)
    outcome = train_candidates(training_job)
    evaluation = MLEvaluation(
        task_type=ml_plan.task_type,
        target_column=ml_plan.target_column,
        feature_columns=list(ml_plan.feature_columns),
        selection_metric=ml_plan.selection_metric,
        selection_rule=outcome.selection_rule,
        rows_total=len(training_job.target),
        rows_used=len(training_job.target),
        rows_dropped=0,
        split=outcome.split,
        random_seed=training_job.seed,
        class_distribution=None,
        class_labels=outcome.class_labels,
        baseline=outcome.baseline,
        candidates=outcome.candidates,
        selected_family=outcome.selected_family,
        test_metrics=outcome.test_metrics,
        confusion_matrix=outcome.confusion_matrix,
        feature_importance=outcome.feature_importance,
        warnings=outcome.warnings,
    )
    return MLTrainingResult(
        model_id=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        dataset_id=DATASET_ID,
        version_id=VERSION_ID,
        version_number=1,
        plan=ml_plan,
        evaluation=evaluation,
        charts=outcome.charts,
        tracking=TrackingReference(experiment_id="1", run_id="abc123"),
        duration_ms=12.5,
        created_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
