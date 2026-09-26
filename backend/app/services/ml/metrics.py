"""Evaluation metrics with explicit handling of undefined values.

scikit-learn signals an undefined metric with a warning and NaN (or an exception).
Here every such case becomes ``None`` plus a named reason; no metric is ever replaced
by 0 or any other stand-in value.

Classification averages are **macro** (every class counts equally, so a minority
class cannot be ignored); ROC-AUC is binary (positive class = the second label in
sorted order) or one-vs-rest macro for multiclass, and needs every class present in
the evaluated split plus a model with ``predict_proba``.
"""

import math
import warnings
from typing import Any

import numpy as np
from sklearn.exceptions import UndefinedMetricWarning
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    mean_absolute_error,
    mean_squared_error,
    precision_score,
    r2_score,
    recall_score,
    roc_auc_score,
)

from app.services.ml.results import ConfusionMatrix, MetricValues

CLASSIFICATION_METRICS = ("accuracy", "precision_macro", "recall_macro", "f1_macro", "roc_auc")
REGRESSION_METRICS = ("mae", "mse", "rmse", "r2")


def _clean(value: Any) -> float | None:
    number = float(value)
    return None if math.isnan(number) or math.isinf(number) else round(number, 6)


def classification_metrics(
    y_true: Any, y_pred: Any, proba: Any | None, labels: list[str]
) -> tuple[MetricValues, list[str]]:
    """Return (metrics, reasons for undefined metrics)."""
    undefined: list[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UndefinedMetricWarning)
        metrics: MetricValues = {
            "accuracy": _clean(accuracy_score(y_true, y_pred)),
            "precision_macro": _clean(
                precision_score(y_true, y_pred, average="macro", zero_division=np.nan)
            ),
            "recall_macro": _clean(
                recall_score(y_true, y_pred, average="macro", zero_division=np.nan)
            ),
            "f1_macro": _clean(f1_score(y_true, y_pred, average="macro", zero_division=np.nan)),
        }
    for name in ("precision_macro", "recall_macro", "f1_macro"):
        if metrics[name] is None:
            undefined.append(f"{name} is undefined (a class was never predicted or present)")
    metrics["roc_auc"] = None
    present = set(np.asarray(y_true).tolist())
    if proba is None:
        undefined.append("roc_auc is undefined (the model gives no probabilities)")
    elif present != set(labels):
        undefined.append("roc_auc is undefined (not every class occurs in this split)")
    elif len(labels) == 2:
        metrics["roc_auc"] = _clean(roc_auc_score(np.asarray(y_true) == labels[1], proba[:, 1]))
    else:
        metrics["roc_auc"] = _clean(
            roc_auc_score(y_true, proba, multi_class="ovr", average="macro", labels=labels)
        )
    return metrics, undefined


def regression_metrics(y_true: Any, y_pred: Any) -> tuple[MetricValues, list[str]]:
    mse = mean_squared_error(y_true, y_pred)
    metrics: MetricValues = {
        "mae": _clean(mean_absolute_error(y_true, y_pred)),
        "mse": _clean(mse),
        "rmse": _clean(math.sqrt(mse)),
        "r2": None,
    }
    undefined: list[str] = []
    values = np.asarray(y_true, dtype=float)
    if len(values) < 2 or np.all(values == values[0]):
        undefined.append("r2 is undefined (fewer than two distinct target values)")
    else:
        metrics["r2"] = _clean(r2_score(y_true, y_pred))
    return metrics, undefined


def confusion(y_true: Any, y_pred: Any, labels: list[str]) -> ConfusionMatrix:
    matrix = confusion_matrix(y_true, y_pred, labels=labels)
    return ConfusionMatrix(labels=labels, matrix=[[int(v) for v in row] for row in matrix])
