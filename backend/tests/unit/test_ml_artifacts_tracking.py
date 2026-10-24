"""Model artifacts (skops, integrity), MLflow tracking (real client, temporary SQLite
store, no external infrastructure) and process isolation (timeout, memory, crashes)."""

import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest
import skops.io
from mlflow import MlflowClient
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer

from app.services.ml import tracking
from app.services.ml.artifacts import MODEL_FILE, file_sha256, load_model, save_model
from app.services.ml.errors import (
    MLDataError,
    MLResourceLimitError,
    MLTrackingNotConfiguredError,
    MLTrackingUnavailableError,
    MLTrainingFailedError,
    MLTrainingTimeoutError,
    ModelArtifactError,
)
from app.services.ml.isolation import InlineRunner, ProcessRunner
from app.services.ml.tracking import (
    CandidateRun,
    MlflowTracker,
    TrackingRequest,
    build_tracker,
    require_tracker,
)
from app.services.ml.training import TrainingOutcome, train_candidates
from tests import ml_targets
from tests.conftest import make_settings
from tests.ml_fakes import job, plan, task


@pytest.fixture(scope="module")
def outcome() -> TrainingOutcome:
    return train_candidates(job(plan(model_families=["random_forest_classifier"])))


@pytest.fixture
def saved(outcome: TrainingOutcome, tmp_path: Path) -> Any:
    return save_model(outcome.pipeline, job().features, tmp_path / "model", max_bytes=50 * 2**20)


# --- artifacts ---------------------------------------------------------------------------------


def test_save_writes_an_mlflow_model_without_pickle_or_data(saved: Any) -> None:
    files = sorted(p.name for p in saved.directory.iterdir())

    assert MODEL_FILE in files
    assert "MLmodel" in files
    assert not any(name.endswith((".pkl", ".pickle")) for name in files)
    assert "input_example.json" not in files  # no dataset rows are copied
    mlmodel = (saved.directory / "MLmodel").read_text()
    assert "skops" in mlmodel
    assert "signature" in mlmodel
    assert saved.sha256 == file_sha256(saved.directory / MODEL_FILE)
    assert saved.size_bytes > 0


def test_load_verifies_the_hash_and_returns_the_pipeline(
    saved: Any, outcome: TrainingOutcome
) -> None:
    model = load_model(saved.directory, expected_sha256=saved.sha256)

    features = job().features.head(5)
    assert isinstance(model, Pipeline)
    assert list(model.predict(features)) == list(outcome.pipeline.predict(features))


def test_a_modified_artifact_is_refused(saved: Any) -> None:
    path = saved.directory / MODEL_FILE
    path.write_bytes(path.read_bytes() + b"tampered")

    with pytest.raises(ModelArtifactError) as info:
        load_model(saved.directory, expected_sha256=saved.sha256)
    assert info.value.code == "MODEL_ARTIFACT_INTEGRITY"


def test_a_missing_artifact_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ModelArtifactError):
        load_model(tmp_path, expected_sha256="0" * 64)


def test_untrusted_types_are_refused_even_with_a_matching_hash(tmp_path: Path) -> None:
    """A crafted artifact referencing os.system is not loaded, whatever its hash."""
    malicious = Pipeline([("run", FunctionTransformer(func=os.system))])
    skops.io.dump(malicious, tmp_path / MODEL_FILE)

    with pytest.raises(ModelArtifactError):
        load_model(tmp_path, expected_sha256=file_sha256(tmp_path / MODEL_FILE))


def test_only_pipelines_are_accepted(tmp_path: Path) -> None:
    skops.io.dump(LogisticRegression(), tmp_path / MODEL_FILE)

    with pytest.raises(ModelArtifactError):
        load_model(tmp_path, expected_sha256=file_sha256(tmp_path / MODEL_FILE))


def test_model_size_limit(outcome: TrainingOutcome, tmp_path: Path) -> None:
    with pytest.raises(MLResourceLimitError) as info:
        save_model(outcome.pipeline, job().features, tmp_path / "m", max_bytes=10)
    assert info.value.code == "ML_MODEL_TOO_LARGE"


# --- MLflow tracking (real client, temporary SQLite store) --------------------------------------


def _request(model_dir: Path) -> TrackingRequest:
    return TrackingRequest(
        run_name="classification-label",
        tags={"ada.dataset_id": "d-1", "ada.owner_id": "o-1", "ada.plan_version": "ml-plan-v1"},
        params={"task_type": "classification", "feature_columns": ["a", "b"], "long": "x" * 900},
        metrics={"test_accuracy": 0.9, "test_roc_auc": None},
        candidates=[
            CandidateRun(
                name="logistic_regression",
                params={"max_iter": 1000},
                metrics={"validation_f1_macro": 0.8},
            )
        ],
        model_dir=model_dir,
        documents={"evaluation.json": {"selected": "logistic_regression"}},
    )


@pytest.fixture
def mlflow_tracker(tmp_path: Path) -> MlflowTracker:
    return MlflowTracker(
        tracking_uri=f"sqlite:///{tmp_path}/mlflow.db",
        experiment_name="unit-tests",
        artifact_location=(tmp_path / "artifacts").as_uri(),
    )


def test_run_params_metrics_tags_children_and_artifacts(
    mlflow_tracker: MlflowTracker, saved: Any, tmp_path: Path
) -> None:
    run = mlflow_tracker.log_training(_request(saved.directory))
    again = mlflow_tracker.log_training(_request(saved.directory))

    client = MlflowClient(tracking_uri=f"sqlite:///{tmp_path}/mlflow.db")
    data = client.get_run(run.run_id)
    assert data.info.status == "FINISHED"
    assert data.data.params["task_type"] == "classification"
    assert data.data.params["feature_columns"] == "a,b"
    assert data.data.params["long"].endswith("...")
    assert len(data.data.params["long"]) == tracking.MAX_PARAM_LENGTH
    assert data.data.metrics == {"test_accuracy": 0.9}  # an undefined metric is absent
    assert data.data.tags["ada.dataset_id"] == "d-1"
    assert data.data.tags["ada.status"] == "complete"
    children = client.search_runs(
        [run.experiment_id], filter_string=f"tags.mlflow.parentRunId = '{run.run_id}'"
    )
    assert [c.data.params["max_iter"] for c in children] == ["1000"]
    assert again.experiment_id == run.experiment_id  # the experiment is reused
    artifacts = {a.path for a in client.list_artifacts(run.run_id)}
    assert {"model", "evaluation.json"} <= artifacts

    downloaded = mlflow_tracker.download_model(run.run_id, tmp_path / "download")
    assert load_model(downloaded, expected_sha256=saved.sha256) is not None


class _BrokenClient:
    def __init__(self, fail_on: str) -> None:
        self.fail_on = fail_on
        self.terminated: list[tuple[str, str]] = []

    def get_experiment_by_name(self, name: str) -> Any:
        if self.fail_on == "experiment":
            raise ConnectionError("mlflow down: http://user:secret@host")
        return type("E", (), {"experiment_id": "7"})()

    def create_run(self, experiment_id: str, **kwargs: Any) -> Any:
        return type("R", (), {"info": type("I", (), {"run_id": "r-1"})()})()

    def log_batch(self, run_id: str, **kwargs: Any) -> None:
        if self.fail_on == "log":
            raise RuntimeError("HTTP 500 from http://user:secret@host")

    def set_terminated(self, run_id: str, status: str) -> None:
        if self.fail_on == "terminate":
            raise RuntimeError("still down")
        self.terminated.append((run_id, status))

    def download_artifacts(self, *args: Any) -> str:
        raise RuntimeError("download failed")


@pytest.mark.parametrize("fail_on", ["experiment", "log", "terminate"])
def test_tracking_failures_are_safe_and_mark_the_run_failed(
    fail_on: str, mlflow_tracker: MlflowTracker, saved: Any, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _BrokenClient(fail_on)
    mlflow_tracker._client = broken  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING), pytest.raises(MLTrackingUnavailableError) as info:
        mlflow_tracker.log_training(_request(saved.directory))

    assert info.value.__cause__ is None
    assert "secret" not in caplog.text
    if fail_on == "log":
        assert broken.terminated == [("r-1", "FAILED")]


def test_download_failures_are_safe(mlflow_tracker: MlflowTracker, tmp_path: Path) -> None:
    mlflow_tracker._client = _BrokenClient("download")  # type: ignore[assignment]

    with pytest.raises(MLTrackingUnavailableError):
        mlflow_tracker.download_model("r-1", tmp_path)


def test_tracker_is_built_only_when_configured(tmp_path: Path) -> None:
    assert build_tracker(make_settings()) is None
    configured = build_tracker(make_settings(mlflow_tracking_uri=f"sqlite:///{tmp_path}/m.db"))
    assert isinstance(configured, MlflowTracker)
    with pytest.raises(MLTrackingNotConfiguredError):
        require_tracker(None)


def test_tracking_request_holds_no_secret_looking_keys(saved: Any) -> None:
    request = _request(saved.directory)
    keys = {*request.tags, *request.params, *request.metrics}

    assert not {
        k for k in keys if any(w in k.lower() for w in ("password", "secret", "token", "api_key"))
    }
    assert json.dumps(request.documents)


# --- isolation --------------------------------------------------------------------------------


def test_inline_runner_reads_prepares_and_trains_in_process(tmp_path: Path) -> None:
    report = InlineRunner()(task(tmp_path, plan(model_families=["logistic_regression"])))

    assert report.outcome.selected_family == "logistic_regression"
    assert report.rows_used + report.rows_dropped == report.rows_total == 400
    assert len(report.sample) == 20  # for the model signature, not the training data


def test_process_runner_gives_the_same_result_as_inline(tmp_path: Path) -> None:
    training = task(
        tmp_path, plan(model_families=["logistic_regression", "random_forest_classifier"])
    )

    isolated = ProcessRunner(timeout_seconds=120, memory_mb=2048)(training)
    inline = InlineRunner()(training)

    assert isolated.outcome.selected_family == inline.outcome.selected_family
    assert isolated.outcome.test_metrics == inline.outcome.test_metrics
    assert isolated.sample.equals(inline.sample)
    assert (isolated.rows_used, isolated.class_counts) == (inline.rows_used, inline.class_counts)
    # The same data through the in-memory path gives the same model.
    direct = train_candidates(
        job(plan(model_families=["logistic_regression", "random_forest_classifier"]))
    )
    assert direct.selected_family == isolated.outcome.selected_family


@pytest.mark.parametrize(
    ("target", "error", "code"),
    [
        (ml_targets.slow, MLTrainingTimeoutError, "ML_TRAINING_TIMEOUT"),
        (ml_targets.memory_hog, MLResourceLimitError, "ML_MEMORY_LIMIT"),
        (ml_targets.raises, MLTrainingFailedError, "ML_TRAINING_FAILED"),
        (ml_targets.data_error, MLDataError, "ML_SINGLE_CLASS"),
        (ml_targets.crash, MLTrainingFailedError, "ML_TRAINING_FAILED"),
    ],
)
def test_process_runner_limits_and_failures(
    target: Any, error: type[Exception], code: str, caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:  # fmt: skip
    runner = ProcessRunner(timeout_seconds=3, memory_mb=512, target=target)

    with caplog.at_level(logging.INFO), pytest.raises(error) as info:
        runner(task(tmp_path, plan(model_families=["logistic_regression"])))

    assert getattr(info.value, "code", None) == code
    assert "/etc/passwd" not in caplog.text  # no traceback or message leaves the child


def test_an_oversized_training_answer_is_a_model_too_large_error(tmp_path: Path) -> None:
    runner = ProcessRunner(
        timeout_seconds=30, memory_mb=8192, max_model_mb=1, target=ml_targets.huge_answer
    )

    with pytest.raises(MLResourceLimitError) as info:
        runner(task(tmp_path, plan(model_families=["logistic_regression"])))

    assert info.value.code == "ML_MODEL_TOO_LARGE"  # refused before it was read
