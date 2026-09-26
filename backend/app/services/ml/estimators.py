"""The allowlist: model family enum -> scikit-learn estimator with fixed hyperparameters.

A plan (and therefore an LLM) can only name a ``ModelFamily`` value. Nothing here is
looked up by a string from outside: ``MODEL_REGISTRY`` is a closed mapping to classes
imported in this module, and every hyperparameter is fixed in code (bounded tree
depth/count and iteration caps keep training time and model size predictable).

Every model is wrapped in one ``Pipeline(preprocess -> model)``. Imputers, the scaler
and the one-hot encoder are fitted by ``Pipeline.fit`` on the training split only, and
the fitted pipeline is the artifact: inference applies exactly the same transforms.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyClassifier, DummyRegressor
from sklearn.ensemble import (
    HistGradientBoostingClassifier,
    HistGradientBoostingRegressor,
    RandomForestClassifier,
    RandomForestRegressor,
)
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from app.services.ml.plan import ModelFamily, PreprocessingConfig, TaskType
from app.services.ml.preparation import FeatureSpec

MISSING_CATEGORY = "__missing__"

# Fixed, bounded hyperparameters. random_state/n_jobs are filled in per training.
_FOREST = {"n_estimators": 100, "max_depth": 16, "min_samples_leaf": 2}
_BOOSTING = {"max_iter": 200, "early_stopping": "auto"}


@dataclass(frozen=True)
class ModelSpec:
    estimator: Callable[..., Any]
    params: dict[str, Any]
    seeded: bool
    parallel: bool


MODEL_REGISTRY: dict[ModelFamily, ModelSpec] = {
    "logistic_regression": ModelSpec(LogisticRegression, {"max_iter": 1000}, True, False),
    "random_forest_classifier": ModelSpec(RandomForestClassifier, _FOREST, True, True),
    "hist_gradient_boosting_classifier": ModelSpec(
        HistGradientBoostingClassifier, _BOOSTING, True, False
    ),
    "linear_regression": ModelSpec(LinearRegression, {}, False, False),
    "random_forest_regressor": ModelSpec(RandomForestRegressor, _FOREST, True, True),
    "hist_gradient_boosting_regressor": ModelSpec(
        HistGradientBoostingRegressor, _BOOSTING, True, False
    ),
}


def hyperparameters(family: ModelFamily) -> dict[str, Any]:
    """The fixed hyperparameters of a family (logged to MLflow)."""
    return dict(MODEL_REGISTRY[family].params)


def make_estimator(family: ModelFamily, *, seed: int, threads: int) -> Any:
    spec = MODEL_REGISTRY[family]
    params = dict(spec.params)
    if spec.seeded:
        params["random_state"] = seed
    if spec.parallel:
        params["n_jobs"] = threads
    return spec.estimator(**params)


def make_baseline(task_type: TaskType) -> Any:
    """Reference point every candidate must beat: majority class / training mean."""
    if task_type == "classification":
        return DummyClassifier(strategy="most_frequent")
    return DummyRegressor(strategy="mean")


def make_preprocessor(specs: list[FeatureSpec], config: PreprocessingConfig) -> ColumnTransformer:
    numeric = [s.name for s in specs if s.kind == "numeric"]
    categorical = [s.name for s in specs if s.kind == "categorical"]
    numeric_steps: list[tuple[str, Any]] = [
        ("impute", SimpleImputer(strategy=config.numeric_imputation))
    ]
    if config.scale_numeric:
        numeric_steps.append(("scale", StandardScaler()))
    categorical_impute = (
        SimpleImputer(strategy="most_frequent")
        if config.categorical_imputation == "most_frequent"
        else SimpleImputer(strategy="constant", fill_value=MISSING_CATEGORY)
    )
    transformers: list[tuple[str, Any, list[str]]] = []
    if numeric:
        transformers.append(("numeric", Pipeline(numeric_steps), numeric))
    if categorical:
        transformers.append(
            (
                "categorical",
                Pipeline(
                    [
                        ("impute", categorical_impute),
                        # Unknown categories at inference time encode as all zeros.
                        (
                            "encode",
                            OneHotEncoder(
                                handle_unknown="ignore", sparse_output=False, dtype=float
                            ),
                        ),
                    ]
                ),
                categorical,
            )
        )
    return ColumnTransformer(transformers, remainder="drop", verbose_feature_names_out=False)


def make_pipeline(
    family: ModelFamily,
    specs: list[FeatureSpec],
    config: PreprocessingConfig,
    *,
    seed: int,
    threads: int,
) -> Pipeline:
    return Pipeline(
        [
            ("preprocess", make_preprocessor(specs, config)),
            ("model", make_estimator(family, seed=seed, threads=threads)),
        ]
    )
