# ML Pipeline

> **Status:** Design (Phase 0). Implemented in Phase 7.

## 1. When ML runs

Only when the orchestrator classifies the question as predictive ("predict churn",
"which customers are likely to leave", "estimate price"). Descriptive questions never
train models. Training is expensive, and it is the wrong tool for answering "what happened".

## 2. Workflow

```mermaid
flowchart TD
    q[Predictive question] --> tgt{"Target column<br/>explicit or profile heuristic"}
    tgt -- "ambiguous / missing" --> clar[Ask for clarification]
    tgt -- found --> task{"Task type<br/>binary or multiclass: classification<br/>numeric continuous: regression"}
    task --> feat["Feature selection<br/>drop ID columns, target leaks, constant, high-null, free text"]
    feat --> split["Train/test split<br/>stratified for classification, fixed seed"]
    split --> pipe["sklearn Pipeline<br/>ColumnTransformer: impute + scale numeric,<br/>impute + one-hot categorical, datetime parts"]
    pipe --> cands["Candidate models<br/>baseline (Dummy), LogisticRegression / Ridge,<br/>RandomForest, XGBoost"]
    cands --> cv["Cross-validation on the train split only"]
    cv --> sel["Select by predefined metric<br/>classification: ROC-AUC (binary) / macro-F1<br/>regression: RMSE"]
    sel --> test["Final evaluation on the held-out test split"]
    test --> log["MLflow: params, metrics, artifacts,<br/>model, dataset version, duration"]
    log --> reg["Register the selected model<br/>in the MLflow Model Registry"]
    reg --> meta["PostgreSQL: ml_experiments + ml_models"]
    meta --> pred{Prediction requested?}
    pred -- yes --> inf[Batch inference with the logged pipeline]
    pred -- no --> rep[Report: metrics, comparison, feature importance]
    inf --> rep
```

## 3. Leakage prevention

- Split **before** fitting anything. All preprocessing lives inside the sklearn `Pipeline`,
  so imputers, scalers and encoders are fitted on training folds only.
- Drop columns that are identifiers or near-duplicates of the target (for example, a column
  whose values determine the target 1:1 on the training set).
- Drop datetime-derived features that postdate the prediction point when the question
  implies one (documented as a limitation: this requires domain knowledge).
- The selection metric is **predefined** per task type. It is never chosen after seeing test results.
- The test split is used exactly once, for the selected model.

## 4. MLflow integration

| What | How |
|---|---|
| Experiment | one per dataset: `{MLFLOW_EXPERIMENT_PREFIX}/{dataset_id}` |
| Run | one parent run per ML analysis, child runs per candidate model |
| Params | model hyperparameters, feature list, target, task type, split and seed |
| Tags | `dataset_version_id`, `dataset_sha256`, `analysis_id`, `user_id` |
| Metrics | CV mean/std, test metrics, training duration |
| Artifacts | confusion matrix / residual plot, feature importance, profile snapshot |
| Model | full preprocessing + estimator pipeline logged with a signature and input example |
| Registry | selected model registered as `ada-{dataset_id}`, a new version per training |

The MLflow tracking server uses PostgreSQL as its backend store and S3 (or the local
emulator) as its artifact store. Our `ml_models` table stores the MLflow run id and model
URI so the API can serve model metadata without querying MLflow.

## 5. Limitations (by design)

- Tabular supervised learning only (classification and regression). No time-series forecasting models.
- Small hyperparameter grids. The aim is sound methodology, not leaderboard scores.
- Automated target detection is heuristic. The system asks when it is unsure.
