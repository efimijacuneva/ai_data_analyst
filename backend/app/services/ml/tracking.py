"""Experiment tracking behind a small interface; MLflow is the implementation.

MLflow owns the ML lifecycle record: one **parent run** per training (params, the
selected model's metrics, tags, the model artifact, a JSON config/evaluation) with one
**nested run** per candidate family (its hyperparameters and train/validation
metrics). The explicit ``MlflowClient`` is used throughout: MLflow's fluent API keeps
a global "active run", which is not safe in a multi-threaded web server.

What is **never** sent to MLflow: API keys, passwords, tokens, prompts, LLM output,
dataset rows (no input example) or file paths of the app. Tags hold internal UUIDs
(owner, dataset, version, workflow, model) and versions only.

Any client error (server down, HTTP error, bad response) becomes
``MLTrackingUnavailableError``; the exception text is not propagated.
"""

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from app.core.config import Settings
from app.services.ml.errors import MLTrackingNotConfiguredError, MLTrackingUnavailableError

logger = logging.getLogger(__name__)

MODEL_ARTIFACT_PATH = "model"
MAX_PARAM_LENGTH = 500  # well under MLflow's limit; long values also go to the JSON artifact


@dataclass(frozen=True)
class CandidateRun:
    name: str
    params: Mapping[str, Any]
    metrics: Mapping[str, float | None]


@dataclass(frozen=True)
class TrackingRequest:
    run_name: str
    tags: Mapping[str, str]
    params: Mapping[str, Any]
    metrics: Mapping[str, float | None]
    candidates: list[CandidateRun]
    model_dir: Path
    documents: Mapping[str, Any] = field(default_factory=dict)  # artifact file -> JSON


@dataclass(frozen=True)
class TrackedRun:
    experiment_id: str
    run_id: str


class ExperimentTracker(Protocol):
    def log_training(self, request: TrackingRequest) -> TrackedRun: ...

    def download_model(self, run_id: str, destination: Path) -> Path: ...


def build_tracker(settings: Settings) -> "MlflowTracker | None":
    if settings.mlflow_tracking_uri is None:
        return None
    return MlflowTracker(
        tracking_uri=settings.mlflow_tracking_uri,
        experiment_name=settings.mlflow_experiment_name,
        artifact_location=settings.mlflow_artifact_location,
        timeout_seconds=settings.mlflow_request_timeout_seconds,
        max_retries=settings.mlflow_max_retries,
    )


def require_tracker(tracker: ExperimentTracker | None) -> ExperimentTracker:
    if tracker is None:
        raise MLTrackingNotConfiguredError()
    return tracker


class MlflowTracker:
    def __init__(
        self,
        *,
        tracking_uri: str,
        experiment_name: str,
        artifact_location: str | None = None,
        timeout_seconds: int = 30,
        max_retries: int = 2,
    ) -> None:
        from mlflow import MlflowClient

        # MLflow's HTTP client reads its timeout/retry budget from the environment.
        os.environ["MLFLOW_HTTP_REQUEST_TIMEOUT"] = str(timeout_seconds)
        os.environ["MLFLOW_HTTP_REQUEST_MAX_RETRIES"] = str(max_retries)
        self._client = MlflowClient(tracking_uri=tracking_uri)
        self._experiment_name = experiment_name
        self._artifact_location = artifact_location
        self._experiment_id: str | None = None

    def log_training(self, request: TrackingRequest) -> TrackedRun:
        from mlflow.entities import Metric, Param, RunTag

        run_id: str | None = None
        try:
            experiment_id = self._experiment()
            run = self._client.create_run(
                experiment_id, tags=dict(request.tags), run_name=request.run_name[:250]
            )
            run_id = run.info.run_id
            self._log(run_id, request.params, request.metrics, Metric, Param)
            for candidate in request.candidates:
                child = self._client.create_run(
                    experiment_id,
                    tags={**request.tags, "mlflow.parentRunId": run_id},
                    run_name=candidate.name,
                )
                self._log(child.info.run_id, candidate.params, candidate.metrics, Metric, Param)
                self._client.set_terminated(child.info.run_id, status="FINISHED")
            for name, document in request.documents.items():
                self._client.log_dict(run_id, document, name)
            self._client.log_artifacts(run_id, str(request.model_dir), MODEL_ARTIFACT_PATH)
            self._client.log_batch(run_id, tags=[RunTag("ada.status", "complete")])
            self._client.set_terminated(run_id, status="FINISHED")
        except Exception as exc:
            logger.error("mlflow_logging_failed", extra={"error_type": type(exc).__name__})
            if run_id is not None:
                self._mark_failed(run_id)
            raise MLTrackingUnavailableError() from None
        return TrackedRun(experiment_id=experiment_id, run_id=run_id)

    def download_model(self, run_id: str, destination: Path) -> Path:
        try:
            path = self._client.download_artifacts(run_id, MODEL_ARTIFACT_PATH, str(destination))
        except Exception as exc:
            logger.error("mlflow_download_failed", extra={"error_type": type(exc).__name__})
            raise MLTrackingUnavailableError() from None
        return Path(path)

    def _experiment(self) -> str:
        if self._experiment_id is None:
            experiment = self._client.get_experiment_by_name(self._experiment_name)
            self._experiment_id = (
                experiment.experiment_id
                if experiment is not None
                else self._client.create_experiment(
                    self._experiment_name, artifact_location=self._artifact_location
                )
            )
        return self._experiment_id

    def _log(
        self,
        run_id: str,
        params: Mapping[str, Any],
        metrics: Mapping[str, float | None],
        metric_type: Any,
        param_type: Any,
    ) -> None:
        self._client.log_batch(
            run_id,
            metrics=[
                metric_type(key, float(value), 0, 0)
                for key, value in metrics.items()
                if value is not None  # an undefined metric is absent, never a stand-in
            ],
            params=[param_type(key, _param(value)) for key, value in params.items()],
        )

    def _mark_failed(self, run_id: str) -> None:
        try:
            self._client.set_terminated(run_id, status="FAILED")
        except Exception:  # best effort: the server may be the reason we failed
            logger.warning("mlflow_mark_failed_failed")


def _param(value: Any) -> str:
    text = ",".join(map(str, value)) if isinstance(value, list | tuple) else str(value)
    return text if len(text) <= MAX_PARAM_LENGTH else text[: MAX_PARAM_LENGTH - 3] + "..."
