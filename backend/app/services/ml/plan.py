"""MLPlan: the typed, allowlisted, versioned description of a supervised ML task.

Like ``AnalysisPlan`` for queries, a plan describes *what* to learn (task, target,
features, candidate model families, split, preprocessing options, selection metric),
never *how*: there is no field that can carry code, an import path, a class name, a
hyperparameter dictionary or a file path. Model families are enum values that
``estimators.py`` maps to scikit-learn classes internally.

This module checks structure only. Schema-aware validation (do the columns exist,
are their types usable, are limits respected) is in ``validation.py``.
"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ML_PLAN_VERSION: Literal["ml-plan-v1"] = "ml-plan-v1"
MAX_PLAN_FEATURES = 200  # structural cap; ML_MAX_FEATURES is the configured limit

TaskType = Literal["classification", "regression"]
ClassificationFamily = Literal[
    "logistic_regression", "random_forest_classifier", "hist_gradient_boosting_classifier"
]
RegressionFamily = Literal[
    "linear_regression", "random_forest_regressor", "hist_gradient_boosting_regressor"
]
ModelFamily = ClassificationFamily | RegressionFamily
ClassificationMetric = Literal["f1_macro", "accuracy", "roc_auc"]
RegressionMetric = Literal["rmse", "mae", "r2"]
SelectionMetric = ClassificationMetric | RegressionMetric

# Deterministic baseline policy: every allowed family, simplest first (ties go to the
# earlier, more interpretable model).
FAMILIES: dict[TaskType, tuple[ModelFamily, ...]] = {
    "classification": (
        "logistic_regression",
        "random_forest_classifier",
        "hist_gradient_boosting_classifier",
    ),
    "regression": (
        "linear_regression",
        "random_forest_regressor",
        "hist_gradient_boosting_regressor",
    ),
}
METRICS: dict[TaskType, tuple[SelectionMetric, ...]] = {
    "classification": ("f1_macro", "accuracy", "roc_auc"),
    "regression": ("rmse", "mae", "r2"),
}
DEFAULT_METRIC: dict[TaskType, SelectionMetric] = {
    "classification": "f1_macro",
    "regression": "rmse",
}
LOWER_IS_BETTER = frozenset({"rmse", "mae", "mse"})

ColumnName = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class _Node(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SplitConfig(_Node):
    """Train/validation/test proportions. Bounds keep every split meaningful."""

    test_size: float = Field(default=0.15, ge=0.1, le=0.3)
    validation_size: float = Field(default=0.15, ge=0.1, le=0.3)
    random_seed: int | None = Field(
        default=None, ge=0, le=2**31 - 1, description="Omit to use ML_RANDOM_SEED."
    )


class PreprocessingConfig(_Node):
    numeric_imputation: Literal["median", "mean"] = "median"
    scale_numeric: bool = True
    categorical_imputation: Literal["most_frequent", "constant"] = "constant"


class EvaluationConfig(_Node):
    selection_metric: SelectionMetric | None = Field(
        default=None,
        description="Validation metric that selects the model; omit for the task default.",
    )


class MLPlan(_Node):
    plan_version: Literal["ml-plan-v1"] = ML_PLAN_VERSION
    task_type: TaskType
    target_column: ColumnName
    feature_columns: list[ColumnName] = Field(min_length=1, max_length=MAX_PLAN_FEATURES)
    model_families: list[ModelFamily] | None = Field(
        default=None,
        min_length=1,
        max_length=3,
        description="Candidates to train and compare; omit for every family of the task.",
    )
    split: SplitConfig = SplitConfig()
    preprocessing: PreprocessingConfig = PreprocessingConfig()
    evaluation: EvaluationConfig = EvaluationConfig()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        folded = [c.casefold() for c in self.feature_columns]
        if len(set(folded)) != len(folded):
            raise ValueError("feature_columns must not repeat a column")
        if self.target_column.casefold() in folded:
            raise ValueError("the target column cannot also be a feature (target leakage)")
        allowed = FAMILIES[self.task_type]
        if self.model_families is not None:
            wrong = [f for f in self.model_families if f not in allowed]
            if wrong:
                raise ValueError(f"model families {wrong} do not fit task '{self.task_type}'")
            if len(set(self.model_families)) != len(self.model_families):
                raise ValueError("model_families must not repeat a family")
        metric = self.evaluation.selection_metric
        if metric is not None and metric not in METRICS[self.task_type]:
            raise ValueError(f"selection metric '{metric}' does not fit task '{self.task_type}'")
        return self

    @property
    def candidates(self) -> tuple[ModelFamily, ...]:
        """Families to train, in the fixed policy order (never the order given)."""
        chosen = set(self.model_families or FAMILIES[self.task_type])
        return tuple(f for f in FAMILIES[self.task_type] if f in chosen)

    @property
    def selection_metric(self) -> SelectionMetric:
        return self.evaluation.selection_metric or DEFAULT_METRIC[self.task_type]
