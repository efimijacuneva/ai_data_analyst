"""Structured, JSON-safe results of the ML engine (API responses and report facts).

Metric values are floats or ``None`` when a metric is undefined for the data (for
example ROC-AUC with a class missing from a split, or R² with a constant target).
An undefined metric is never replaced by a made-up number; a warning says why.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.analysis.results import JsonScalar, ResultColumn
from app.services.ml.plan import MLPlan, ModelFamily, SelectionMetric, TaskType

MetricValues = dict[str, float | None]
ChartName = Literal[
    "confusion_matrix",
    "feature_importance",
    "metric_comparison",
    "predicted_vs_actual",
    "residual_distribution",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MLWarning(_Frozen):
    code: str
    message: str


class SplitCounts(_Frozen):
    train: int
    validation: int
    test: int


class CandidateResult(_Frozen):
    model_family: ModelFamily
    train_metrics: MetricValues
    validation_metrics: MetricValues
    fit_seconds: float
    selected: bool


class BaselineResult(_Frozen):
    strategy: Literal["most_frequent", "mean"]
    validation_metrics: MetricValues


class ConfusionMatrix(_Frozen):
    labels: list[str]
    matrix: list[list[int]] = Field(description="Rows = actual class, columns = predicted.")


class FeatureImportance(_Frozen):
    feature: str
    importance: float
    std: float


class MLChartData(_Frozen):
    """Chart-ready data; the agent layer turns it into a validated VisualizationSpec."""

    name: ChartName
    title: str
    columns: list[ResultColumn]
    rows: list[list[JsonScalar]]


class MLEvaluation(_Frozen):
    task_type: TaskType
    target_column: str
    feature_columns: list[str]
    selection_metric: SelectionMetric
    selection_rule: str
    rows_total: int
    rows_used: int
    rows_dropped: int
    split: SplitCounts
    random_seed: int
    class_distribution: dict[str, int] | None
    class_labels: list[str] | None
    baseline: BaselineResult
    candidates: list[CandidateResult]
    selected_family: ModelFamily
    test_metrics: MetricValues = Field(
        description="Selected model only: the test split is used once."
    )
    confusion_matrix: ConfusionMatrix | None
    feature_importance: list[FeatureImportance]
    warnings: list[MLWarning]


class TrackingReference(_Frozen):
    experiment_id: str
    run_id: str


class MLTrainingResult(_Frozen):
    model_id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    plan: MLPlan
    evaluation: MLEvaluation
    charts: list[MLChartData]
    tracking: TrackingReference
    duration_ms: float
    created_at: datetime


class FeatureSchemaEntry(_Frozen):
    name: str
    dtype: str
    logical_type: str
    kind: Literal["numeric", "categorical"]


class ModelInfo(_Frozen):
    model_id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    task_type: TaskType
    target_column: str
    model_family: ModelFamily
    selection_metric: SelectionMetric
    feature_schema: list[FeatureSchemaEntry]
    class_labels: list[str] | None
    test_metrics: MetricValues
    plan: MLPlan
    evaluation: MLEvaluation
    tracking: TrackingReference
    created_at: datetime


class Prediction(_Frozen):
    prediction: str | float
    probabilities: dict[str, float] | None = None


class PredictionResult(_Frozen):
    model_id: uuid.UUID
    task_type: TaskType
    target_column: str
    model_family: ModelFamily
    predictions: list[Prediction]
