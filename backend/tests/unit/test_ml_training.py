"""Training, evaluation and model selection (inline, deterministic synthetic data)."""

import typing
import warnings
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sklearn.exceptions import ConvergenceWarning
from sklearn.pipeline import Pipeline

from app.services.ml import estimators, training
from app.services.ml.estimators import MODEL_REGISTRY, hyperparameters, make_estimator
from app.services.ml.metrics import classification_metrics, confusion, regression_metrics
from app.services.ml.plan import FAMILIES, ModelFamily
from app.services.ml.results import CandidateResult
from app.services.ml.training import TrainingOutcome, train_candidates
from tests.ml_fakes import job, plan, synthetic_frame

CLASSIFICATION_KEYS = {"accuracy", "precision_macro", "recall_macro", "f1_macro", "roc_auc"}
REGRESSION_KEYS = {"mae", "mse", "rmse", "r2"}


@pytest.fixture(scope="module")
def classification() -> TrainingOutcome:
    return train_candidates(job(plan()))


@pytest.fixture(scope="module")
def regression() -> TrainingOutcome:
    return train_candidates(job(plan("regression")))


# --- registry ------------------------------------------------------------------------------


def test_registry_is_exactly_the_allowlist() -> None:
    allowed = set(typing.get_args(typing.get_args(ModelFamily)[0])) | set(
        typing.get_args(typing.get_args(ModelFamily)[1])
    )
    assert set(MODEL_REGISTRY) == allowed == {f for fs in FAMILIES.values() for f in fs}
    for family, spec in MODEL_REGISTRY.items():
        assert spec.estimator.__module__.startswith("sklearn."), family


def test_estimators_get_fixed_bounded_hyperparameters() -> None:
    forest = make_estimator("random_forest_classifier", seed=3, threads=2)
    boosting = make_estimator("hist_gradient_boosting_regressor", seed=3, threads=2)

    assert (forest.n_estimators, forest.max_depth, forest.random_state, forest.n_jobs) == (
        100,
        16,
        3,
        2,
    )
    assert (boosting.max_iter, boosting.random_state) == (200, 3)
    assert hyperparameters("linear_regression") == {}
    hyperparameters("random_forest_classifier")["n_estimators"] = 10**9  # a copy
    assert MODEL_REGISTRY["random_forest_classifier"].params["n_estimators"] == 100


# --- classification --------------------------------------------------------------------------


def test_classification_trains_every_candidate_and_selects_by_validation(
    classification: TrainingOutcome,
) -> None:
    candidates = classification.candidates

    assert [c.model_family for c in candidates] == list(FAMILIES["classification"])
    assert sum(c.selected for c in candidates) == 1
    best = max(c.validation_metrics["f1_macro"] or 0 for c in candidates)
    assert next(c for c in candidates if c.selected).validation_metrics["f1_macro"] == best
    assert classification.selected_family == next(c for c in candidates if c.selected).model_family
    assert set(classification.test_metrics) == CLASSIFICATION_KEYS
    assert all(v is not None for v in classification.test_metrics.values())
    assert isinstance(classification.pipeline, Pipeline)
    assert "test split is used once" in classification.selection_rule


def test_the_model_beats_the_baseline(classification: TrainingOutcome) -> None:
    chosen = next(c for c in classification.candidates if c.selected)

    assert classification.baseline.strategy == "most_frequent"
    model_f1 = chosen.validation_metrics["f1_macro"]
    baseline_f1 = classification.baseline.validation_metrics["f1_macro"]
    assert model_f1 is not None
    assert baseline_f1 is not None
    assert model_f1 > baseline_f1
    assert "ml_not_better_than_baseline" not in [w.code for w in classification.warnings]


def test_split_is_70_15_15_and_stratified(classification: TrainingOutcome) -> None:
    split = classification.split

    # 70/15/15 of 400 rows, up to one row of rounding per split.
    assert split.train + split.validation + split.test == 400
    assert (split.train, split.validation, split.test) == pytest.approx((280, 60, 60), abs=1)
    matrix = classification.confusion_matrix
    assert matrix is not None
    assert matrix.labels == ["no", "yes"]
    per_class_test = [sum(row) for row in matrix.matrix]
    overall = synthetic_frame()["label"].value_counts(normalize=True).sort_index().tolist()
    assert per_class_test == pytest.approx([p * split.test for p in overall], abs=1.5)
    assert sum(per_class_test) == split.test


def test_training_is_deterministic_and_seeded() -> None:
    first = train_candidates(job(plan()))
    second = train_candidates(job(plan()))
    other_seed = train_candidates(job(plan(), seed=7))

    assert first.test_metrics == second.test_metrics
    assert [c.validation_metrics for c in first.candidates] == [
        c.validation_metrics for c in second.candidates
    ]
    assert first.feature_importance == second.feature_importance
    assert first.test_metrics != other_seed.test_metrics


def test_charts_and_importance(classification: TrainingOutcome) -> None:
    names = [c.name for c in classification.charts]

    assert names == ["metric_comparison", "confusion_matrix", "feature_importance"]
    comparison = classification.charts[0]
    assert comparison.rows[0][0] == "baseline"
    assert len(comparison.rows) == 4
    matrix_chart = classification.charts[1]
    assert sum(typing.cast(int, r[2]) for r in matrix_chart.rows) == classification.split.test
    features = [i.feature for i in classification.feature_importance]
    assert sorted(features) == ["active", "age", "income", "segment"]
    assert features[0] in {"income", "age", "segment"}  # the real signal, not the noise


# --- regression ------------------------------------------------------------------------------


def test_regression(regression: TrainingOutcome) -> None:
    assert regression.class_labels is None
    assert regression.confusion_matrix is None
    assert regression.baseline.strategy == "mean"
    assert set(regression.test_metrics) == REGRESSION_KEYS
    chosen = next(c for c in regression.candidates if c.selected)
    lowest = min(c.validation_metrics["rmse"] or np.inf for c in regression.candidates)
    assert chosen.validation_metrics["rmse"] == lowest
    r2 = regression.test_metrics["r2"]
    assert r2 is not None
    assert r2 > 0.5
    assert [c.name for c in regression.charts] == [
        "metric_comparison", "predicted_vs_actual", "residual_distribution", "feature_importance",
    ]  # fmt: skip


def test_other_selection_metrics() -> None:
    by_r2 = train_candidates(job(plan("regression", evaluation={"selection_metric": "r2"})))
    by_auc = train_candidates(job(plan(evaluation={"selection_metric": "roc_auc"})))

    best_r2 = max(c.validation_metrics["r2"] or -np.inf for c in by_r2.candidates)
    assert next(c for c in by_r2.candidates if c.selected).validation_metrics["r2"] == best_r2
    assert "highest validation roc_auc" in by_auc.selection_rule
    assert "lowest validation rmse" in train_candidates(job(plan("regression"))).selection_rule


# --- no leakage: preprocessing is fitted on the training split only ---------------------------


def test_preprocessing_is_fitted_on_the_training_split_only() -> None:
    frame = synthetic_frame()
    training_job = job(plan(model_families=["logistic_regression"]), frame)
    outcome = train_candidates(training_job)

    preprocess = outcome.pipeline.named_steps["preprocess"]
    numeric = preprocess.named_transformers_["numeric"]
    fitted_median = numeric.named_steps["impute"].statistics_[1]  # income
    fitted_mean = numeric.named_steps["scale"].mean_[1]
    everything = training_job.features["income"]

    # Recompute the training split exactly as the trainer does.
    from sklearn.model_selection import train_test_split

    x_rest, _, y_rest, _ = train_test_split(
        training_job.features, training_job.target, test_size=0.15, random_state=42,
        stratify=training_job.target,
    )  # fmt: skip
    x_train, _, _, _ = train_test_split(
        x_rest, y_rest, test_size=0.15 / 0.85, random_state=42, stratify=y_rest
    )
    assert fitted_median == pytest.approx(x_train["income"].median())
    assert fitted_mean == pytest.approx(x_train["income"].mean())
    assert fitted_mean != pytest.approx(everything.mean())
    encoder = preprocess.named_transformers_["categorical"].named_steps["encode"]
    assert encoder.handle_unknown == "ignore"


def test_missing_values_and_unknown_categories_at_prediction_time(
    classification: TrainingOutcome,
) -> None:
    unseen = pd.DataFrame(
        {"age": [np.nan], "income": [np.nan], "segment": ["never-seen"], "active": [np.nan]}
    ).astype({"segment": object, "active": object})

    prediction = classification.pipeline.predict(unseen)

    assert prediction[0] in {"yes", "no"}


# --- warnings -------------------------------------------------------------------------------


def test_duplicate_rows_across_splits_and_unseen_categories() -> None:
    frame = pd.concat([synthetic_frame(200)] * 2, ignore_index=True)  # every row twice
    frame.loc[frame.index % 50 == 0, "segment"] = [f"rare{i}" for i in range(8)]

    found = [w.code for w in train_candidates(job(plan(), frame)).warnings]

    assert "ml_duplicate_rows_across_splits" in found
    assert "ml_unseen_categories" in found


def test_overfitting_and_near_perfect_warnings() -> None:
    frame = synthetic_frame()
    frame["label"] = np.where(frame["income"] > 70_000, "yes", "no")  # trivially learnable
    near_perfect = train_candidates(job(plan(model_families=["random_forest_classifier"]), frame))
    noise = synthetic_frame()
    noise["label"] = np.random.default_rng(1).choice(["yes", "no"], len(noise))
    overfit = train_candidates(job(plan(model_families=["random_forest_classifier"]), noise))

    assert "ml_near_perfect_score" in [w.code for w in near_perfect.warnings]
    found = [w.code for w in overfit.warnings]
    assert "ml_overfitting" in found
    assert "ml_not_better_than_baseline" in found or "ml_overfitting" in found


def test_convergence_problems_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    original = estimators.make_estimator

    def tiny(family: Any, *, seed: int, threads: int) -> Any:
        model = original(family, seed=seed, threads=threads)
        if family == "logistic_regression":
            model.set_params(max_iter=1)
        return model

    monkeypatch.setattr(estimators, "make_estimator", tiny)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)  # proves the trainer captures it
        outcome = train_candidates(job(plan(model_families=["logistic_regression"])))

    assert "ml_convergence" in [w.code for w in outcome.warnings]


def test_undefined_selection_metric_keeps_the_first_candidate() -> None:
    trainer = training._Trainer(job(plan()))
    candidates = [
        CandidateResult(
            model_family=f,
            train_metrics={},
            validation_metrics={"f1_macro": None},
            fit_seconds=0.1,
            selected=False,
        )
        for f in FAMILIES["classification"]
    ]

    assert trainer._select(candidates) == "logistic_regression"
    assert trainer.warnings[0].code == "ml_selection_metric_undefined"


def test_ties_go_to_the_simpler_family() -> None:
    trainer = training._Trainer(job(plan()))
    candidates = [
        CandidateResult(
            model_family=f,
            train_metrics={},
            validation_metrics={"f1_macro": 0.8},
            fit_seconds=0.1,
            selected=False,
        )
        for f in FAMILIES["classification"]
    ]

    assert trainer._select(candidates) == "logistic_regression"


# --- metrics: undefined values are None, never invented --------------------------------------


def test_classification_metric_edge_cases() -> None:
    labels = ["a", "b", "c"]
    y_true = np.array(["a", "a", "b", "b"])  # class "c" absent
    y_pred = np.array(["a", "a", "b", "a"])
    proba = np.array([[0.8, 0.1, 0.1]] * 4)

    metrics, undefined = classification_metrics(y_true, y_pred, proba, labels)
    no_proba, reasons = classification_metrics(y_true, y_pred, None, labels)

    assert metrics["accuracy"] == 0.75
    assert metrics["roc_auc"] is None
    assert any("not every class" in r for r in undefined)
    assert no_proba["roc_auc"] is None
    assert any("no probabilities" in r for r in reasons)


def test_precision_undefined_when_a_class_is_never_predicted() -> None:
    labels = ["a", "b"]
    metrics, undefined = classification_metrics(
        np.array(["b", "b"]), np.array(["b", "b"]), np.array([[0.2, 0.8]] * 2), labels
    )

    assert metrics["accuracy"] == 1.0
    assert metrics["roc_auc"] is None  # one class in y_true
    assert undefined


def test_multiclass_roc_auc() -> None:
    labels = ["a", "b", "c"]
    y = np.array(["a", "b", "c", "a", "b", "c"])
    proba = np.eye(3)[[0, 1, 2, 0, 1, 2]] * 0.8 + 0.2 / 3

    metrics, _ = classification_metrics(y, y, proba, labels)

    assert metrics["roc_auc"] == 1.0
    assert confusion(y, y, labels).matrix == [[2, 0, 0], [0, 2, 0], [0, 0, 2]]


def test_regression_metric_edge_cases() -> None:
    metrics, undefined = regression_metrics(np.array([3.0, 3.0]), np.array([2.0, 4.0]))

    assert (metrics["mae"], metrics["mse"], metrics["rmse"]) == (1.0, 1.0, 1.0)
    assert metrics["r2"] is None
    assert undefined == ["r2 is undefined (fewer than two distinct target values)"]
    good, none = regression_metrics(np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]))
    assert (good["r2"], none) == (1.0, [])


# --- defensive branches ----------------------------------------------------------------------


def test_preprocessor_options() -> None:
    from app.services.ml.estimators import make_preprocessor
    from app.services.ml.plan import PreprocessingConfig
    from app.services.ml.preparation import FeatureSpec

    numeric = FeatureSpec("n", "double", "float", "numeric")
    categorical = FeatureSpec("c", "string", "string", "categorical")
    no_scaling = make_preprocessor(
        [numeric, categorical],
        PreprocessingConfig(scale_numeric=False, categorical_imputation="most_frequent"),
    )
    only_numeric = make_preprocessor([numeric], PreprocessingConfig())
    only_categorical = make_preprocessor([categorical], PreprocessingConfig())

    steps = {name: step for name, step, _ in no_scaling.transformers}
    assert [name for name, _ in steps["numeric"].steps] == ["impute"]
    assert steps["categorical"].named_steps["impute"].strategy == "most_frequent"
    assert [t[0] for t in only_numeric.transformers] == ["numeric"]
    assert [t[0] for t in only_categorical.transformers] == ["categorical"]


def test_probabilities_need_predict_proba_and_matching_classes() -> None:
    trainer = training._Trainer(job(plan()))
    features = job().features.head(3)

    class NoProba:
        pass

    class OtherClasses:
        classes_ = np.array(["x", "y"])

        def predict_proba(self, x: Any) -> Any:
            return np.full((len(x), 2), 0.5)

    assert trainer._probabilities(NoProba(), features) is None
    assert trainer._probabilities(OtherClasses(), features) is None


def test_quality_warning_edge_cases() -> None:
    trainer = training._Trainer(job(plan()))
    worse = CandidateResult(
        model_family="logistic_regression",
        train_metrics={"f1_macro": 0.5},
        validation_metrics={"f1_macro": 0.4},
        fit_seconds=0.1,
        selected=True,
    )
    undefined = worse.model_copy(update={"validation_metrics": {"f1_macro": None}})

    trainer._quality_warnings(worse, {"f1_macro": 0.45})
    trainer._quality_warnings(undefined, {"f1_macro": 0.45})

    assert [w.code for w in trainer.warnings] == ["ml_not_better_than_baseline"]


def test_warnings_are_deduplicated_and_empty_importance_has_no_chart() -> None:
    from app.services.ml.results import MLWarning

    warning = MLWarning(code="x", message="y")
    assert training._dedupe([warning, warning]) == [warning]
    trainer = training._Trainer(job(plan("regression")))
    charts = trainer._charts([], {"rmse": 1.0}, None, [], pd.Series([1.0]), np.array([1.0]))
    assert "feature_importance" not in [c.name for c in charts]


def test_undefined_f1_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ml import metrics as metrics_module

    monkeypatch.setattr(metrics_module, "f1_score", lambda *a, **k: float("nan"))

    values, undefined = classification_metrics(
        np.array(["a", "b"]), np.array(["a", "b"]), None, ["a", "b"]
    )

    assert values["f1_macro"] is None
    assert any(r.startswith("f1_macro is undefined") for r in undefined)


def test_near_perfect_check_needs_variation() -> None:
    from app.services.ml.preparation import FeatureSpec, _near_perfect_predictor

    spec = FeatureSpec("x", "double", "float", "numeric")
    values = pd.Series([1.0, np.nan, np.nan, np.nan])
    target = pd.Series([1.0, 2.0, 3.0, 4.0])

    assert _near_perfect_predictor(values, target, spec, plan("regression")) is False
