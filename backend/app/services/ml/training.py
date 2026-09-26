"""Deterministic training and evaluation (pure: data in, fitted pipeline and facts out).

``train_candidates`` has no I/O, no database, no network and no MLflow; the service
may run it in a separate, killable process (isolation.py). Method:

1. **Split** (seeded, stratified by class for classification): test first, then a
   validation split from the remainder: 70 / 15 / 15 by default.
2. **Baseline**: majority class / training mean, fitted on train, scored on validation.
3. **Candidates**: each allowlisted family in a full preprocessing + model pipeline,
   fitted on train only; train and validation metrics.
4. **Selection**: the best validation value of the plan's selection metric (higher is
   better, except RMSE/MAE/MSE); ties go to the earlier (simpler) family. The test
   split is **not** used to select.
5. **Test**: the selected model only, once.
6. **Warnings** (never silent): duplicate rows across train/test, categories unseen in
   training, convergence problems, undefined metrics, train-validation gap above
   0.15 (classification metrics, all in [0, 1]) or 0.20 R² (regression), validation
   scores of 0.99+ (a common leakage symptom), no improvement over the baseline.
7. **Explanations**: permutation importance of the selected model on (at most 2,000
   rows of) the validation split: the drop in macro-F1 / R² when a feature is shuffled.
"""

import time
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from joblib import parallel_config
from sklearn.exceptions import ConvergenceWarning, UndefinedMetricWarning
from sklearn.inspection import permutation_importance
from sklearn.model_selection import train_test_split
from threadpoolctl import threadpool_limits

from app.services.analysis.results import ResultColumn
from app.services.analysis.types import LogicalType
from app.services.ml.estimators import make_baseline, make_pipeline
from app.services.ml.metrics import classification_metrics, confusion, regression_metrics
from app.services.ml.plan import LOWER_IS_BETTER, MLPlan, ModelFamily
from app.services.ml.preparation import FeatureSpec
from app.services.ml.results import (
    BaselineResult,
    CandidateResult,
    ConfusionMatrix,
    FeatureImportance,
    MetricValues,
    MLChartData,
    MLWarning,
    SplitCounts,
)

OVERFIT_GAP_CLASSIFICATION = 0.15
OVERFIT_GAP_R2 = 0.20
NEAR_PERFECT_SCORE = 0.99
IMPORTANCE_ROWS = 2000
IMPORTANCE_REPEATS = 3
MAX_IMPORTANCE_BARS = 20
MAX_SCATTER_POINTS = 500
MAX_RESIDUALS = 1000


@dataclass(frozen=True)
class TrainingJob:
    plan: MLPlan
    features: pd.DataFrame
    target: pd.Series
    specs: list[FeatureSpec]
    seed: int
    threads: int


@dataclass
class TrainingOutcome:
    split: SplitCounts
    class_labels: list[str] | None
    baseline: BaselineResult
    candidates: list[CandidateResult]
    selected_family: ModelFamily
    selection_rule: str
    test_metrics: MetricValues
    confusion_matrix: ConfusionMatrix | None
    feature_importance: list[FeatureImportance]
    charts: list[MLChartData]
    warnings: list[MLWarning]
    pipeline: Any  # the fitted, selected sklearn Pipeline


def train_candidates(job: TrainingJob) -> TrainingOutcome:
    # Threads, not processes: training may itself run in a (daemonic) child process,
    # and native pools are capped to ML_THREADS.
    with threadpool_limits(limits=job.threads), parallel_config(backend="threading"):
        return _Trainer(job).run()


class _Trainer:
    def __init__(self, job: TrainingJob) -> None:
        self.job = job
        self.plan = job.plan
        self.classification = job.plan.task_type == "classification"
        self.labels: list[str] | None = (
            sorted(str(v) for v in job.target.unique()) if self.classification else None
        )
        self.warnings: list[MLWarning] = []

    # --- steps ---------------------------------------------------------------------------

    def run(self) -> TrainingOutcome:
        plan, seed = self.plan, self.job.seed
        x_train, x_val, x_test, y_train, y_val, y_test = self._split()
        self._check_overlap(x_train, y_train, x_test, y_test)
        self._check_unseen_categories(x_train, [x_val, x_test])

        baseline_model = make_baseline(plan.task_type).fit(x_train, y_train)
        baseline_metrics = self._evaluate(baseline_model, x_val, y_val, record=False)

        candidates: list[CandidateResult] = []
        fitted: dict[ModelFamily, Any] = {}
        for family in plan.candidates:
            pipeline = make_pipeline(
                family, self.job.specs, plan.preprocessing, seed=seed, threads=self.job.threads
            )
            started = time.perf_counter()
            self._fit(family, pipeline, x_train, y_train)
            fit_seconds = round(time.perf_counter() - started, 3)
            candidates.append(
                CandidateResult(
                    model_family=family,
                    train_metrics=self._evaluate(pipeline, x_train, y_train, record=False),
                    validation_metrics=self._evaluate(pipeline, x_val, y_val),
                    fit_seconds=fit_seconds,
                    selected=False,
                )
            )
            fitted[family] = pipeline

        selected = self._select(candidates)
        candidates = [
            c.model_copy(update={"selected": c.model_family == selected}) for c in candidates
        ]
        chosen = next(c for c in candidates if c.selected)
        pipeline = fitted[selected]
        test_metrics = self._evaluate(pipeline, x_test, y_test)
        self._quality_warnings(chosen, baseline_metrics)

        test_predictions = pipeline.predict(x_test)
        matrix = (
            confusion(y_test.to_numpy(), test_predictions, self.labels)
            if self.labels is not None
            else None
        )
        importance = self._importance(pipeline, x_val, y_val)
        return TrainingOutcome(
            split=SplitCounts(train=len(y_train), validation=len(y_val), test=len(y_test)),
            class_labels=self.labels,
            baseline=BaselineResult(
                strategy="most_frequent" if self.classification else "mean",
                validation_metrics=baseline_metrics,
            ),
            candidates=candidates,
            selected_family=selected,
            selection_rule=self._rule(),
            test_metrics=test_metrics,
            confusion_matrix=matrix,
            feature_importance=importance,
            charts=self._charts(
                candidates, baseline_metrics, matrix, importance, y_test, test_predictions
            ),
            warnings=_dedupe(self.warnings),
            pipeline=pipeline,
        )

    def _split(self) -> tuple[Any, ...]:
        plan, seed = self.plan, self.job.seed
        x, y = self.job.features, self.job.target
        x_rest, x_test, y_rest, y_test = train_test_split(
            x,
            y,
            test_size=plan.split.test_size,
            random_state=seed,
            stratify=y if self.classification else None,
        )
        validation_fraction = plan.split.validation_size / (1 - plan.split.test_size)
        x_train, x_val, y_train, y_val = train_test_split(
            x_rest,
            y_rest,
            test_size=validation_fraction,
            random_state=seed,
            stratify=y_rest if self.classification else None,
        )
        return x_train, x_val, x_test, y_train, y_val, y_test

    def _fit(self, family: ModelFamily, pipeline: Any, x: pd.DataFrame, y: pd.Series) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            pipeline.fit(x, y)
        if any(issubclass(w.category, ConvergenceWarning) for w in caught):
            self.warnings.append(
                MLWarning(
                    code="ml_convergence",
                    message=f"{family} did not fully converge within its iteration limit.",
                )
            )

    def _evaluate(
        self, model: Any, x: pd.DataFrame, y: pd.Series, *, record: bool = True
    ) -> MetricValues:
        predicted = model.predict(x)
        if self.labels is None:
            metrics, undefined = regression_metrics(y.to_numpy(float), predicted)
        else:
            metrics, undefined = classification_metrics(
                y.to_numpy(), predicted, self._probabilities(model, x), self.labels
            )
        if record:
            self.warnings.extend(
                MLWarning(code="ml_metric_undefined", message=r) for r in undefined
            )
        return metrics

    def _probabilities(self, model: Any, x: pd.DataFrame) -> Any | None:
        if not hasattr(model, "predict_proba"):
            return None
        proba = model.predict_proba(x)
        classes = [str(c) for c in model.classes_]
        assert self.labels is not None  # noqa: S101 - classification only
        if set(classes) != set(self.labels):
            return None
        return proba[:, [classes.index(label) for label in self.labels]]

    def _select(self, candidates: list[CandidateResult]) -> ModelFamily:
        metric = self.plan.selection_metric
        scored = [
            (c.validation_metrics.get(metric), index, c.model_family)
            for index, c in enumerate(candidates)
        ]
        defined = [(v, i, f) for v, i, f in scored if v is not None]
        if not defined:
            self.warnings.append(
                MLWarning(
                    code="ml_selection_metric_undefined",
                    message=f"Validation {metric} is undefined for every candidate; the first "
                    f"candidate in policy order was kept.",
                )
            )
            return candidates[0].model_family
        sign = 1 if metric in LOWER_IS_BETTER else -1
        return min(defined, key=lambda t: (sign * t[0], t[1]))[2]

    def _rule(self) -> str:
        metric = self.plan.selection_metric
        direction = "lowest" if metric in LOWER_IS_BETTER else "highest"
        return (
            f"{direction} validation {metric}; ties go to the earlier family in policy order; "
            f"the test split is used once, for the selected model"
        )

    # --- checks ---------------------------------------------------------------------------

    def _check_overlap(
        self, x_train: pd.DataFrame, y_train: pd.Series, x_test: pd.DataFrame, y_test: pd.Series
    ) -> None:
        def row_hashes(x: pd.DataFrame, y: pd.Series) -> set[int]:
            frame = x.assign(__target__=y.to_numpy())
            return set(pd.util.hash_pandas_object(frame, index=False).tolist())

        train = row_hashes(x_train, y_train)
        test_frame = x_test.assign(__target__=y_test.to_numpy())
        shared = sum(h in train for h in pd.util.hash_pandas_object(test_frame, index=False))
        if shared:
            self.warnings.append(
                MLWarning(
                    code="ml_duplicate_rows_across_splits",
                    message=f"{shared} test rows also occur in the training split (duplicate "
                    f"rows in the dataset); test metrics may be optimistic.",
                )
            )

    def _check_unseen_categories(self, x_train: pd.DataFrame, others: list[pd.DataFrame]) -> None:
        unseen = 0
        for spec in self.job.specs:
            if spec.kind != "categorical":
                continue
            known = set(x_train[spec.name].dropna())
            for frame in others:
                values = frame[spec.name].dropna()
                unseen += int((~values.isin(known)).sum())
        if unseen:
            self.warnings.append(
                MLWarning(
                    code="ml_unseen_categories",
                    message=f"{unseen} validation/test values belong to categories never seen "
                    f"in training; they are encoded as unknown.",
                )
            )

    def _quality_warnings(self, chosen: CandidateResult, baseline: MetricValues) -> None:
        metric = self.plan.selection_metric
        family = chosen.model_family
        gap_metric = metric if self.classification else "r2"
        gap_limit = OVERFIT_GAP_CLASSIFICATION if self.classification else OVERFIT_GAP_R2
        train_value = chosen.train_metrics.get(gap_metric)
        val_value = chosen.validation_metrics.get(gap_metric)
        if (
            gap_metric not in LOWER_IS_BETTER
            and train_value is not None
            and val_value is not None
            and train_value - val_value > gap_limit
        ):
            self.warnings.append(
                MLWarning(
                    code="ml_overfitting",
                    message=f"{family}: training {gap_metric} {train_value} vs validation "
                    f"{val_value}; the model may be overfitting.",
                )
            )
        score_metric = metric if self.classification else "r2"
        score = chosen.validation_metrics.get(score_metric)
        if (
            score_metric not in LOWER_IS_BETTER
            and score is not None
            and score >= NEAR_PERFECT_SCORE
        ):
            self.warnings.append(
                MLWarning(
                    code="ml_near_perfect_score",
                    message=f"Validation {score_metric} is {score}; near-perfect scores often "
                    f"indicate target leakage.",
                )
            )
        value, reference = chosen.validation_metrics.get(metric), baseline.get(metric)
        if value is not None and reference is not None:
            better = value < reference if metric in LOWER_IS_BETTER else value > reference
            if not better:
                self.warnings.append(
                    MLWarning(
                        code="ml_not_better_than_baseline",
                        message=f"{family} (validation {metric} {value}) does not beat the "
                        f"baseline ({reference}).",
                    )
                )

    # --- explanations and charts ------------------------------------------------------------

    def _importance(
        self, pipeline: Any, x_val: pd.DataFrame, y_val: pd.Series
    ) -> list[FeatureImportance]:
        x, y = x_val.head(IMPORTANCE_ROWS), y_val.head(IMPORTANCE_ROWS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UndefinedMetricWarning)
            result = permutation_importance(
                pipeline,
                x,
                y,
                scoring="f1_macro" if self.classification else "r2",
                n_repeats=IMPORTANCE_REPEATS,
                random_state=self.job.seed,
                n_jobs=1,
            )
        items = [
            FeatureImportance(
                feature=name,
                importance=round(float(mean), 6),
                std=round(float(std), 6),
            )
            for name, mean, std in zip(
                x.columns, result.importances_mean, result.importances_std, strict=True
            )
            if np.isfinite(mean) and np.isfinite(std)
        ]
        return sorted(items, key=lambda i: (-i.importance, i.feature))

    def _charts(
        self,
        candidates: list[CandidateResult],
        baseline: MetricValues,
        matrix: ConfusionMatrix | None,
        importance: list[FeatureImportance],
        y_test: pd.Series,
        predicted: Any,
    ) -> list[MLChartData]:
        metric = self.plan.selection_metric
        target = self.plan.target_column
        charts = [
            MLChartData(
                name="metric_comparison",
                title=f"Validation {metric} by model family"[:200],
                columns=[
                    ResultColumn(name="model_family", type=LogicalType.STRING),
                    ResultColumn(name=metric, type=LogicalType.FLOAT),
                ],
                rows=[["baseline", baseline.get(metric)]]
                + [[c.model_family, c.validation_metrics.get(metric)] for c in candidates],
            )
        ]
        if matrix is not None:
            charts.append(
                MLChartData(
                    name="confusion_matrix",
                    title="Confusion matrix (test split)",
                    columns=[
                        ResultColumn(name="actual", type=LogicalType.STRING),
                        ResultColumn(name="predicted", type=LogicalType.STRING),
                        ResultColumn(name="count", type=LogicalType.INTEGER),
                    ],
                    rows=[
                        [actual, predicted_label, matrix.matrix[i][j]]
                        for i, actual in enumerate(matrix.labels)
                        for j, predicted_label in enumerate(matrix.labels)
                    ],
                )
            )
        else:
            actual = y_test.to_numpy(float)
            predicted_values = np.asarray(predicted, dtype=float)
            charts.append(
                MLChartData(
                    name="predicted_vs_actual",
                    title=f"Predicted vs actual {target} (test split)"[:200],
                    columns=[
                        ResultColumn(name="actual", type=LogicalType.FLOAT),
                        ResultColumn(name="predicted", type=LogicalType.FLOAT),
                    ],
                    rows=[
                        [round(float(a), 6), round(float(p), 6)]
                        for a, p in zip(
                            actual[:MAX_SCATTER_POINTS],
                            predicted_values[:MAX_SCATTER_POINTS],
                            strict=True,
                        )
                    ],
                )
            )
            charts.append(
                MLChartData(
                    name="residual_distribution",
                    title="Residuals: actual minus predicted (test split)",
                    columns=[ResultColumn(name="residual", type=LogicalType.FLOAT)],
                    rows=[
                        [round(float(a - p), 6)]
                        for a, p in zip(
                            actual[:MAX_RESIDUALS], predicted_values[:MAX_RESIDUALS], strict=True
                        )
                    ],
                )
            )
        if importance:
            charts.append(
                MLChartData(
                    name="feature_importance",
                    title="Permutation feature importance (validation split)",
                    columns=[
                        ResultColumn(name="feature", type=LogicalType.STRING),
                        ResultColumn(name="importance", type=LogicalType.FLOAT),
                    ],
                    rows=[[i.feature, i.importance] for i in importance[:MAX_IMPORTANCE_BARS]],
                )
            )
        return charts


def _dedupe(items: list[MLWarning]) -> list[MLWarning]:
    seen: set[tuple[str, str]] = set()
    unique = []
    for item in items:
        key = (item.code, item.message)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique
