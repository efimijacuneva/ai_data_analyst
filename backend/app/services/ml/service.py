"""MLService: owner-scoped, deterministic training, evaluation, tracking and inference.

    train:   resolve version (owner-scoped) -> row limit -> validate plan against the
             stored schema/profile -> download the version's Parquet copy -> in an
             isolated process: read target + feature columns, prepare (checks),
             train/evaluate -> save model (skops, hash, size limit) -> MLflow run
             -> ml_models row
    predict: owner-scoped model row -> validate rows against the stored feature schema
             -> load artifact (hash-verified, no pickle) -> predict

Usable without any LLM: the API trains from an explicit MLPlan, and the agent
workflow calls ``train`` with a plan it produced and validated.
"""

import logging
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy.orm import Session

from app.core.admission import Admission, get_admission
from app.core.config import Settings
from app.core.logging import bind_context
from app.db.models.ml_model import MLModel
from app.db.repositories.datasets import DatasetRepository
from app.db.repositories.ml_models import MLModelRepository
from app.services.analysis.errors import PlanIssue
from app.services.data.versions import download_version_parquet, resolve_owned_version
from app.services.ml.artifacts import load_model, save_model
from app.services.ml.errors import (
    InvalidMLPlanError,
    MLResourceLimitError,
    MLTrackingUnavailableError,
    ModelNotFoundError,
    PredictionInputError,
)
from app.services.ml.estimators import hyperparameters
from app.services.ml.isolation import InlineRunner, ProcessRunner, TrainingRunner, TrainingTask
from app.services.ml.plan import MLPlan
from app.services.ml.preparation import FeatureSpec, PrepLimits, feature_specs, model_frame
from app.services.ml.results import (
    FeatureSchemaEntry,
    MLEvaluation,
    MLTrainingResult,
    ModelInfo,
    Prediction,
    PredictionResult,
    TrackingReference,
)
from app.services.ml.tracking import (
    CandidateRun,
    ExperimentTracker,
    TrackingRequest,
    require_tracker,
)
from app.services.ml.training import TrainingOutcome
from app.services.ml.validation import MLLimits, ml_columns, validate_ml_plan
from app.services.storage.base import ObjectStorage

logger = logging.getLogger(__name__)

MAX_INPUT_ISSUES = 20
# Shared by every service instance in the process; each request applies its own
# settings' capacity (ML_MODEL_CACHE_SIZE).
_model_cache: "OrderedDict[tuple[uuid.UUID, str], Any]" = OrderedDict()
_cache_lock = threading.Lock()
# Signalled whenever a load ends: requests waiting for a free load place look again.
_load_ended = threading.Condition(_cache_lock)
_active_loads = 0  # loads running now (stuck ones included), under _cache_lock


class _Load:
    """A model being downloaded and verified; requests for the same model wait for it."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.done = threading.Event()
        self.pipeline: Any = None
        self.error: BaseException | None = None


_loading: dict[tuple[uuid.UUID, str], _Load] = {}


def build_runner(settings: Settings) -> TrainingRunner:
    if settings.ml_isolation == "inline":
        return InlineRunner()
    return ProcessRunner(
        timeout_seconds=settings.ml_train_timeout_seconds,
        memory_mb=settings.ml_max_memory_mb,
        max_model_mb=settings.ml_max_model_mb,
    )


class MLService:
    def __init__(
        self,
        session: Session,
        storage: ObjectStorage,
        settings: Settings,
        *,
        tracker: ExperimentTracker | None,
        runner: TrainingRunner | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        admission: Admission | None = None,
    ) -> None:
        self._session = session
        self._datasets = DatasetRepository(session)
        self._models = MLModelRepository(session)
        self._storage = storage
        self._settings = settings
        self._tracker = tracker
        self._runner = runner or build_runner(settings)
        self._clock = clock
        self._admission = admission or get_admission(settings)

    # --- training -------------------------------------------------------------------------

    def train(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        plan: MLPlan,
        version_id: uuid.UUID | None = None,
        workflow_id: uuid.UUID | None = None,
    ) -> MLTrainingResult:
        started = time.perf_counter()
        settings = self._settings
        tracker = require_tracker(self._tracker)
        version = resolve_owned_version(self._datasets, owner_id, dataset_id, version_id)
        if version.row_count > settings.ml_max_rows:
            raise MLResourceLimitError(
                f"The dataset has {version.row_count:,} rows; ML training is limited to "
                f"{settings.ml_max_rows:,}.",
                code="ML_TOO_MANY_ROWS",
            )
        columns = {c.name: c for c in ml_columns(version.column_schema, version.profile)}
        issues = validate_ml_plan(plan, columns.values(), MLLimits.from_settings(settings))
        if issues:
            raise InvalidMLPlanError(issues)
        specs = feature_specs(plan, columns)
        seed = (
            plan.split.random_seed
            if plan.split.random_seed is not None
            else settings.ml_random_seed
        )
        model_id = uuid.uuid4()

        # Validated first: a plan that cannot train never takes a training slot.
        with (
            self._admission.hold("training"),
            bind_context(user_id=str(owner_id), dataset_id=str(dataset_id)),
            tempfile.TemporaryDirectory(prefix="ada-ml-") as workdir,
        ):
            parquet_path = Path(workdir) / "data.parquet"
            download_version_parquet(self._storage, version, parquet_path)
            report = self._runner(
                TrainingTask(
                    parquet_path=parquet_path,
                    plan=plan,
                    specs=specs,
                    limits=self._prep_limits(),
                    seed=seed,
                    threads=settings.ml_threads,
                )
            )
            outcome = report.outcome
            saved = save_model(
                outcome.pipeline,
                report.sample,
                Path(workdir) / "model",
                max_bytes=settings.ml_max_model_mb * 1024 * 1024,
            )
            evaluation = MLEvaluation(
                task_type=plan.task_type,
                target_column=plan.target_column,
                feature_columns=list(plan.feature_columns),
                selection_metric=plan.selection_metric,
                selection_rule=outcome.selection_rule,
                rows_total=report.rows_total,
                rows_used=report.rows_used,
                rows_dropped=report.rows_dropped,
                split=outcome.split,
                random_seed=seed,
                class_distribution=report.class_counts,
                class_labels=outcome.class_labels,
                baseline=outcome.baseline,
                candidates=outcome.candidates,
                selected_family=outcome.selected_family,
                test_metrics=outcome.test_metrics,
                confusion_matrix=outcome.confusion_matrix,
                feature_importance=outcome.feature_importance,
                warnings=[*report.warnings, *outcome.warnings],
            )
            tracked = tracker.log_training(
                self._tracking_request(
                    model_id,
                    owner_id,
                    version.dataset_id,
                    version.id,
                    workflow_id,
                    plan,
                    evaluation,
                    outcome,
                    saved.directory,
                )
            )

        created_at = self._clock()
        record = MLModel(
            id=model_id,
            owner_id=owner_id,
            dataset_id=version.dataset_id,
            dataset_version_id=version.id,
            workflow_id=workflow_id,
            plan_version=plan.plan_version,
            task_type=plan.task_type,
            target_column=plan.target_column,
            model_family=outcome.selected_family,
            selection_metric=plan.selection_metric,
            plan=plan.model_dump(mode="json"),
            feature_schema=[_schema_entry(s).model_dump() for s in specs],
            class_labels=outcome.class_labels,
            test_metrics=dict(outcome.test_metrics),
            evaluation=evaluation.model_dump(mode="json"),
            mlflow_experiment_id=tracked.experiment_id,
            mlflow_run_id=tracked.run_id,
            artifact_sha256=saved.sha256,
            artifact_size_bytes=saved.size_bytes,
            app_version=settings.app_version,
            created_at=created_at,
        )
        self._models.add(record)
        self._session.commit()

        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info(
            "ml_training_completed",
            extra={
                # Shape and outcome only: no values, no column contents.
                "model_id": str(model_id),
                "dataset_id": str(dataset_id),
                "version_id": str(version.id),
                "task_type": plan.task_type,
                "model_family": outcome.selected_family,
                "candidates": len(outcome.candidates),
                "rows_used": report.rows_used,
                "features": len(specs),
                "warnings": len(evaluation.warnings),
                "mlflow_run_id": tracked.run_id,
                "duration_ms": duration_ms,
            },
        )
        return MLTrainingResult(
            model_id=model_id,
            dataset_id=version.dataset_id,
            version_id=version.id,
            version_number=version.version_number,
            plan=plan,
            evaluation=evaluation,
            charts=outcome.charts,
            tracking=TrackingReference(experiment_id=tracked.experiment_id, run_id=tracked.run_id),
            duration_ms=duration_ms,
            created_at=created_at,
        )

    def _prep_limits(self) -> PrepLimits:
        s = self._settings
        return PrepLimits(
            min_rows=s.ml_min_rows,
            max_classes=s.ml_max_classes,
            min_class_rows=s.ml_min_class_rows,
            max_categories=s.ml_max_categories,
            max_matrix_cells=s.ml_max_matrix_cells,
        )

    def _tracking_request(
        self,
        model_id: uuid.UUID,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        version_id: uuid.UUID,
        workflow_id: uuid.UUID | None,
        plan: MLPlan,
        evaluation: MLEvaluation,
        outcome: TrainingOutcome,
        model_dir: Path,
    ) -> TrackingRequest:
        split = evaluation.split
        tags = {
            "ada.model_id": str(model_id),
            "ada.owner_id": str(owner_id),
            "ada.dataset_id": str(dataset_id),
            "ada.dataset_version_id": str(version_id),
            "ada.workflow_id": str(workflow_id) if workflow_id else "none",
            "ada.app_version": self._settings.app_version,
            "ada.plan_version": plan.plan_version,
        }
        params: dict[str, Any] = {
            "task_type": plan.task_type,
            "target_column": plan.target_column,
            "feature_columns": list(plan.feature_columns),
            "feature_count": len(plan.feature_columns),
            "candidate_families": list(plan.candidates),
            "selected_family": outcome.selected_family,
            "selection_metric": plan.selection_metric,
            "random_seed": evaluation.random_seed,
            "test_size": plan.split.test_size,
            "validation_size": plan.split.validation_size,
            "rows_train": split.train,
            "rows_validation": split.validation,
            "rows_test": split.test,
            "rows_dropped": evaluation.rows_dropped,
            "numeric_imputation": plan.preprocessing.numeric_imputation,
            "scale_numeric": plan.preprocessing.scale_numeric,
            "categorical_imputation": plan.preprocessing.categorical_imputation,
        }
        chosen = next(c for c in outcome.candidates if c.selected)
        metrics: dict[str, float | None] = {
            **{f"train_{k}": v for k, v in chosen.train_metrics.items()},
            **{f"validation_{k}": v for k, v in chosen.validation_metrics.items()},
            **{f"test_{k}": v for k, v in outcome.test_metrics.items()},
            **{
                f"baseline_validation_{k}": v
                for k, v in outcome.baseline.validation_metrics.items()
            },
        }
        candidates = [
            CandidateRun(
                name=c.model_family,
                params={"model_family": c.model_family, **hyperparameters(c.model_family)},
                metrics={
                    **{f"train_{k}": v for k, v in c.train_metrics.items()},
                    **{f"validation_{k}": v for k, v in c.validation_metrics.items()},
                    "fit_seconds": c.fit_seconds,
                },
            )
            for c in outcome.candidates
        ]
        return TrackingRequest(
            run_name=f"{plan.task_type}-{plan.target_column}",
            tags=tags,
            params=params,
            metrics=metrics,
            candidates=candidates,
            model_dir=model_dir,
            documents={
                "ml_plan.json": plan.model_dump(mode="json"),
                "evaluation.json": evaluation.model_dump(mode="json"),
            },
        )

    # --- models -----------------------------------------------------------------------------

    def get_model(self, owner_id: uuid.UUID, model_id: uuid.UUID) -> ModelInfo:
        return _model_info(self._owned(owner_id, model_id))

    def list_models(
        self, owner_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[ModelInfo], int]:
        rows = self._models.list_owned(owner_id, limit=limit, offset=offset)
        return [_model_info(r) for r in rows], self._models.count_owned(owner_id)

    def _owned(self, owner_id: uuid.UUID, model_id: uuid.UUID) -> MLModel:
        record = self._models.get_owned(model_id, owner_id)
        if record is None:
            raise ModelNotFoundError()
        return record

    # --- inference ------------------------------------------------------------------------

    def predict(
        self, owner_id: uuid.UUID, model_id: uuid.UUID, rows: list[dict[str, Any]]
    ) -> PredictionResult:
        record = self._owned(owner_id, model_id)
        if len(rows) > self._settings.ml_max_prediction_rows:
            raise PredictionInputError(
                [
                    PlanIssue(
                        "rows",
                        "too_many_rows",
                        f"At most {self._settings.ml_max_prediction_rows} rows per request.",
                    )
                ]
            )
        specs = [FeatureSpec(**entry) for entry in record.feature_schema]
        issues = validate_prediction_rows(rows, specs)
        if issues:
            raise PredictionInputError(issues)
        frame = model_frame(pd.DataFrame(rows, columns=[s.name for s in specs]), specs)
        pipeline = self._load_pipeline(record)
        predicted = pipeline.predict(frame)
        predictions: list[Prediction]
        if record.task_type == "classification":
            classes = [str(c) for c in pipeline.classes_]
            proba = pipeline.predict_proba(frame)
            predictions = [
                Prediction(
                    prediction=str(value),
                    probabilities={
                        c: round(float(p), 6) for c, p in zip(classes, row, strict=True)
                    },
                )
                for value, row in zip(predicted, proba, strict=True)
            ]
        else:
            predictions = [Prediction(prediction=round(float(v), 6)) for v in predicted]
        logger.info(
            "ml_prediction_completed",
            extra={"model_id": str(model_id), "rows": len(rows)},
        )
        return PredictionResult(
            model_id=record.id,
            task_type=record.task_type,  # type: ignore[arg-type]
            target_column=record.target_column,
            model_family=record.model_family,  # type: ignore[arg-type]
            predictions=predictions,
        )

    def _load_pipeline(self, record: MLModel) -> Any:
        """The verified pipeline: from the cache, or downloaded and checked once.

        Concurrent requests for a model that is not cached share one download and one
        integrity check (each copy would cost the model's full memory); a failure reaches
        every waiting request. A download cannot take longer than ``_load_wait_seconds``
        with its retries: past that it is stuck, and its waiters answer 503. At most
        ML_MAX_MODEL_LOADS loads run in the process, stuck ones included (their threads
        cannot be killed, so they keep their place until they end): a new load, including
        one replacing a stuck load, starts only in a free place, and a request that finds
        none waits for one within the same bound, then answers 503. A load that ends late is
        still verified before it is cached. The key includes the artifact hash, and the
        caller has already resolved the record for its owner.
        """
        global _active_loads
        key = (record.id, record.artifact_sha256)
        capacity = self._settings.ml_model_cache_size
        bound = self._load_wait_seconds()
        give_up = time.monotonic() + bound
        with _load_ended:
            while True:
                if capacity and key in _model_cache:
                    _model_cache.move_to_end(key)
                    return _model_cache[key]
                load = _loading.get(key)
                if load is not None and time.monotonic() - load.started <= bound:
                    leader = False  # one is running: wait for it
                    break
                if _active_loads < self._settings.ml_max_model_loads:
                    load = _loading[key] = _Load()
                    _active_loads += 1
                    leader = True
                    break
                remaining = give_up - time.monotonic()
                if remaining <= 0:
                    logger.error("ml_model_loads_exhausted", extra={"model_id": str(record.id)})
                    raise MLTrackingUnavailableError()
                _load_ended.wait(min(remaining, 1.0))
        if not leader:
            if load.done.wait(max(load.started + bound - time.monotonic(), 0)):
                if load.error is not None:
                    raise load.error
                return load.pipeline
            logger.error("ml_model_load_stuck", extra={"model_id": str(record.id)})
            raise MLTrackingUnavailableError()
        started = time.monotonic()
        try:
            load.pipeline = self._download_and_verify(record)
        except BaseException as exc:
            load.error = exc
            raise
        else:
            # With its duration: the acceptance run measures how many loads overlapped.
            logger.info(
                "ml_model_loaded",
                extra={
                    "model_id": str(record.id),
                    "load_seconds": round(time.monotonic() - started, 3),
                },
            )
        finally:
            with _load_ended:
                # Verified (hash and loader) like any load, also when it ended late.
                if capacity and load.error is None:
                    _model_cache[key] = load.pipeline
                    while len(_model_cache) > capacity:
                        _model_cache.popitem(last=False)
                if _loading.get(key) is load:  # not replaced in the meantime
                    del _loading[key]
                _active_loads -= 1
                _load_ended.notify_all()
            load.done.set()
        return load.pipeline

    def _download_and_verify(self, record: MLModel) -> Any:
        tracker = require_tracker(self._tracker)
        with tempfile.TemporaryDirectory(prefix="ada-model-") as workdir:
            directory = tracker.download_model(record.mlflow_run_id, Path(workdir))
            return load_model(directory, expected_sha256=record.artifact_sha256)

    def _load_wait_seconds(self) -> float:
        # Longer than a download can take with its retries, plus loading and checking.
        settings = self._settings
        return settings.mlflow_request_timeout_seconds * (settings.mlflow_max_retries + 1) + 60


def clear_model_cache() -> None:
    with _cache_lock:
        _model_cache.clear()


def validate_prediction_rows(
    rows: list[dict[str, Any]], specs: list[FeatureSpec]
) -> list[PlanIssue]:
    """Each row must have exactly the model's features, with values of the right kind."""
    names = {s.name for s in specs}
    issues: list[PlanIssue] = []
    for index, row in enumerate(rows):
        for missing in sorted(names - row.keys()):
            issues.append(
                PlanIssue(f"rows[{index}]", "missing_feature", f"Missing feature '{missing}'.")
            )
        for extra in sorted(row.keys() - names):
            issues.append(
                PlanIssue(f"rows[{index}]", "unknown_feature", f"Unknown feature '{extra}'.")
            )
        for spec in specs:
            if spec.name in row and not _accepts(spec, row[spec.name]):
                issues.append(
                    PlanIssue(
                        f"rows[{index}].{spec.name}",
                        "invalid_value_type",
                        f"'{spec.name}' expects a {spec.logical_type} value or null.",
                    )
                )
        if len(issues) >= MAX_INPUT_ISSUES:
            break
    return issues[:MAX_INPUT_ISSUES]


def _accepts(spec: FeatureSpec, value: Any) -> bool:
    if value is None:
        return True
    if spec.logical_type == "boolean":
        return isinstance(value, bool)
    if spec.kind == "numeric":
        return isinstance(value, int | float) and not isinstance(value, bool)
    return isinstance(value, str)


def _schema_entry(spec: FeatureSpec) -> FeatureSchemaEntry:
    return FeatureSchemaEntry(
        name=spec.name, dtype=spec.dtype, logical_type=spec.logical_type, kind=spec.kind
    )


def _model_info(record: MLModel) -> ModelInfo:
    return ModelInfo(
        model_id=record.id,
        dataset_id=record.dataset_id,
        version_id=record.dataset_version_id,
        task_type=record.task_type,  # type: ignore[arg-type]
        target_column=record.target_column,
        model_family=record.model_family,  # type: ignore[arg-type]
        selection_metric=record.selection_metric,  # type: ignore[arg-type]
        feature_schema=[FeatureSchemaEntry.model_validate(e) for e in record.feature_schema],
        class_labels=record.class_labels,
        test_metrics=record.test_metrics,
        plan=MLPlan.model_validate(record.plan),
        evaluation=MLEvaluation.model_validate(record.evaluation),
        tracking=TrackingReference(
            experiment_id=record.mlflow_experiment_id, run_id=record.mlflow_run_id
        ),
        created_at=record.created_at,
    )
