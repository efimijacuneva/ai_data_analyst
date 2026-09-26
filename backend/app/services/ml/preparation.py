"""Deterministic dataset preparation for supervised ML (no user code, no LLM).

    Arrow table (target + features only)  ->  normalised pandas frame  ->  row filter
    (invalid targets)  ->  data checks (hard failures / warnings)  ->  PreparedData

Normalisation (``model_frame``) is shared by training and inference, so a model sees
the same representation in both: numeric features as float64 (missing = NaN),
boolean and text features as string categories (missing = NaN). Imputation, scaling
and encoding are *not* done here: they are fitted inside the model pipeline on the
training split only (see estimators.py), which is what prevents leakage.

Rules (thresholds are documented with their rationale in docs/ml-pipeline.md):

* rows whose target is missing (and, for regression, NaN or infinite) are removed and
  counted; every other row is kept;
* hard failures: fewer than ML_MIN_ROWS usable rows; a single class; more than
  ML_MAX_CLASSES classes; a class with fewer than ML_MIN_CLASS_ROWS rows; a constant
  regression target; a feature that is a copy of the target; a text feature with more
  than ML_MAX_CATEGORIES categories; a feature at least 95% missing; an estimated
  training matrix above ML_MAX_MATRIX_CELLS;
* warnings: features at least 50% missing, constant features, a feature that almost
  perfectly predicts the target (|r| >= 0.99, or a category that maps to one class on
  every row), removed target rows.
"""

import math
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd

from app.services.analysis.types import NUMERIC
from app.services.ml.errors import MLDataError, MLResourceLimitError
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLWarning
from app.services.ml.validation import MOSTLY_MISSING_PCT, MLColumn

HIGH_MISSING_FRACTION = 0.5
LEAKAGE_CORRELATION = 0.99
FeatureKind = Literal["numeric", "categorical"]


@dataclass(frozen=True)
class FeatureSpec:
    """One feature as the model sees it; stored with the model for inference checks."""

    name: str
    dtype: str
    logical_type: str
    kind: FeatureKind


@dataclass(frozen=True)
class PrepLimits:
    min_rows: int
    max_classes: int
    min_class_rows: int
    max_categories: int
    max_matrix_cells: int


@dataclass
class PreparedData:
    features: pd.DataFrame
    target: pd.Series
    specs: list[FeatureSpec]
    rows_total: int
    rows_dropped: int
    class_counts: dict[str, int] | None
    warnings: list[MLWarning] = field(default_factory=list)


def feature_specs(plan: MLPlan, columns: dict[str, MLColumn]) -> list[FeatureSpec]:
    specs = []
    for name in plan.feature_columns:
        column = columns[name]
        kind: FeatureKind = "numeric" if column.logical_type in NUMERIC else "categorical"
        specs.append(FeatureSpec(name, column.dtype, column.logical_type.value, kind))
    return specs


def category(value: Any) -> Any:
    """Canonical category label: None/NaN stay missing, booleans are 'true'/'false',
    integral floats lose their '.0' (so an integer column read with nulls matches)."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return np.nan
    if value is pd.NA:
        return np.nan
    if isinstance(value, bool | np.bool_):
        return "true" if value else "false"
    if isinstance(value, float | np.floating) and float(value).is_integer():
        return str(int(value))
    return str(value)


def model_frame(frame: pd.DataFrame, specs: list[FeatureSpec]) -> pd.DataFrame:
    """The model's input representation (identical for training and inference)."""
    columns: dict[str, pd.Series] = {}
    for spec in specs:
        values = frame[spec.name]
        if spec.kind == "numeric":
            columns[spec.name] = pd.to_numeric(values, errors="coerce").astype("float64")
        else:
            columns[spec.name] = values.astype(object).map(category).astype(object)
    return pd.DataFrame(columns, index=frame.index)


def prepare(
    frame: pd.DataFrame,
    plan: MLPlan,
    specs: list[FeatureSpec],
    limits: PrepLimits,
) -> PreparedData:
    rows_total = len(frame)
    raw_target = frame[plan.target_column]
    target: pd.Series
    if plan.task_type == "regression":
        target = pd.to_numeric(raw_target, errors="coerce").astype("float64")
        valid = target.notna() & np.isfinite(target.fillna(0.0))
    else:
        target = raw_target.astype(object).map(category)
        valid = target.notna()
    keep = valid.to_numpy()
    rows_dropped = int((~keep).sum())
    features = model_frame(frame.loc[keep], specs).reset_index(drop=True)
    kept = target.loc[keep].reset_index(drop=True)
    target = kept.astype(str) if plan.task_type == "classification" else kept

    warnings: list[MLWarning] = []
    if rows_dropped:
        warnings.append(
            MLWarning(
                code="ml_dropped_target_rows",
                message=f"{rows_dropped} of {rows_total} rows have no valid target value "
                f"and were excluded.",
            )
        )
    if len(target) < limits.min_rows:
        raise MLDataError(
            f"Only {len(target)} rows have a valid target; at least {limits.min_rows} are "
            f"required.",
            code="ML_TOO_FEW_ROWS",
        )

    class_counts = _check_target(plan, target, limits)
    for spec in specs:
        warnings.extend(_check_feature(spec, features[spec.name], target, plan, limits))
    _check_matrix_size(plan, specs, features, limits)
    return PreparedData(
        features=features,
        target=target,
        specs=specs,
        rows_total=rows_total,
        rows_dropped=rows_dropped,
        class_counts=class_counts,
        warnings=warnings,
    )


def _check_target(plan: MLPlan, target: pd.Series, limits: PrepLimits) -> dict[str, int] | None:
    name = plan.target_column
    if plan.task_type == "regression":
        if target.nunique() < 2:
            raise MLDataError(f"'{name}' has a single value.", code="ML_CONSTANT_TARGET")
        return None
    counts = {str(k): int(v) for k, v in target.value_counts().sort_index().items()}
    if len(counts) < 2:
        raise MLDataError(
            f"'{name}' has a single class; classification needs at least two.",
            code="ML_SINGLE_CLASS",
        )
    if len(counts) > limits.max_classes:
        raise MLDataError(
            f"'{name}' has {len(counts)} classes; at most {limits.max_classes} are supported.",
            code="ML_TOO_MANY_CLASSES",
        )
    smallest = min(counts.values())
    if smallest < limits.min_class_rows:
        raise MLDataError(
            f"A class of '{name}' has only {smallest} rows; every class needs at least "
            f"{limits.min_class_rows} for a stratified train/validation/test split.",
            code="ML_CLASS_TOO_SMALL",
        )
    return counts


def _check_feature(
    spec: FeatureSpec, values: pd.Series, target: pd.Series, plan: MLPlan, limits: PrepLimits
) -> list[MLWarning]:
    name = spec.name
    missing = float(values.isna().mean())
    if missing * 100 >= MOSTLY_MISSING_PCT:
        raise MLDataError(
            f"Feature '{name}' is {missing:.0%} missing.", code="ML_MOSTLY_MISSING_FEATURE"
        )
    distinct = int(values.nunique(dropna=True))
    if spec.kind == "categorical" and distinct > limits.max_categories:
        raise MLDataError(
            f"Feature '{name}' has {distinct} categories; at most {limits.max_categories} "
            f"are supported.",
            code="ML_HIGH_CARDINALITY",
        )
    if _is_copy_of_target(values, target, spec, plan):
        raise MLDataError(
            f"Feature '{name}' is identical to the target '{plan.target_column}'.",
            code="ML_TARGET_LEAKAGE",
        )
    warnings = []
    if missing >= HIGH_MISSING_FRACTION:
        warnings.append(
            MLWarning(
                code="ml_missing_values",
                message=f"Feature '{name}' is {missing:.0%} missing; values are imputed.",
            )
        )
    if distinct <= 1:
        warnings.append(
            MLWarning(
                code="ml_constant_feature",
                message=f"Feature '{name}' has a single value and carries no signal.",
            )
        )
    elif _near_perfect_predictor(values, target, spec, plan):
        warnings.append(
            MLWarning(
                code="ml_suspected_leakage",
                message=f"Feature '{name}' almost perfectly predicts the target; check that "
                f"it is known before the outcome (possible target leakage).",
            )
        )
    return warnings


def _is_copy_of_target(
    values: pd.Series, target: pd.Series, spec: FeatureSpec, plan: MLPlan
) -> bool:
    if values.isna().any():
        return False
    if spec.kind == "numeric" and plan.task_type == "regression":
        return bool(np.array_equal(values.to_numpy(float), target.to_numpy(float)))
    labels = values.map(category) if spec.kind == "numeric" else values
    return bool((labels.astype(str).to_numpy() == target.astype(str).to_numpy()).all())


def _near_perfect_predictor(
    values: pd.Series, target: pd.Series, spec: FeatureSpec, plan: MLPlan
) -> bool:
    if plan.task_type == "regression":
        if spec.kind != "numeric":
            return False
        mask = values.notna().to_numpy()
        x, y = values.to_numpy(float)[mask], target.to_numpy(float)[mask]
        if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
            return False
        return bool(abs(np.corrcoef(x, y)[0, 1]) >= LEAKAGE_CORRELATION)
    if spec.kind != "categorical":
        return False
    known = values.notna()
    per_value = target[known].groupby(values[known]).nunique()
    return bool(len(per_value) >= 2 and (per_value == 1).all())


def _check_matrix_size(
    plan: MLPlan, specs: list[FeatureSpec], features: pd.DataFrame, limits: PrepLimits
) -> None:
    width = 0
    for spec in specs:
        if spec.kind == "numeric":
            width += 1
        else:
            column = features[spec.name]
            width += int(column.nunique(dropna=True)) + int(column.isna().any())
    train_fraction = 1 - plan.split.test_size - plan.split.validation_size
    cells = math.ceil(len(features) * train_fraction) * max(width, 1)
    if cells > limits.max_matrix_cells:
        raise MLResourceLimitError(
            f"The encoded training matrix would have about {cells:,} cells; the limit is "
            f"{limits.max_matrix_cells:,}. Use fewer rows, features or categories.",
            code="ML_MATRIX_TOO_LARGE",
        )
