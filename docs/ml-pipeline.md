# ML Pipeline

> **Status:** implemented. Code: `backend/app/services/ml/` (engine),
> `backend/app/agents/ml_planner.py` (LLM planning), `backend/app/api/routes/models.py`
> (API). Decisions: ADR-011 (MLflow), ADR-026 (ML architecture).

## 1. Principle: the model chooses *what* to learn, deterministic code does the learning

| Work | Who does it | Never |
|---|---|---|
| "Is this an ML request?" | intent router → `RouteDecision.intent = "ml"` | a model naming a graph node |
| Task, target, features | LLM → `MLPlannerOutput` → strict, versioned **`MLPlan`** | code, SQL, class names, imports, hyperparameters, paths |
| Checking the plan | `validate_ml_plan` against the version's schema and profile (bounded LLM repair) | trusting model output |
| Preparing the data | `preparation.py` (fixed rules, no user code) | arbitrary transformations |
| Training and evaluation | `training.py`: allowlisted scikit-learn pipelines, seeded split, metric-based selection | the LLM executing anything |
| Tracking | MLflow (runs, params, metrics, model artifact) | secrets, prompts or dataset rows in MLflow |
| Inference | `MLService.predict` with the hash-verified, pickle-free artifact | the LLM running predictions |
| Explaining | grounded narrative (the LLM report writer and grounding check) | invented metrics or causal claims |

```text
MLPlan (enums + column names) -> schema validation -> preparation -> split -> Pipeline(preprocess -> model)
      -> evaluation -> selection -> MLflow run + skops artifact -> owner-scoped ml_models row
```

## 2. Workflow

```mermaid
flowchart TD
    q["Question: 'predict churn'"] --> r["intent router<br/>RouteDecision intent=ml"]
    r --> ctx[dataset context<br/>schema + profile, no rows]
    ctx --> p["ml_planner (LLM)<br/>MLPlannerOutput → MLPlan"]
    p -->|"unusable answer,<br/>attempts left"| p
    p --> v["ml_validator<br/>structure + schema/profile rules"]
    v -->|"invalid, attempts left<br/>(plan + issues)"| p
    v -->|valid| t["ml_trainer → MLService.train<br/>(owner-bound tool, training slot)"]
    t --> iso["isolated process<br/>time + memory limits, killed if the slot is lost"]
    iso --> prep["read target + features,<br/>prepare: invalid targets removed,<br/>hard rules, warnings"]
    prep --> split["seeded split 70/15/15<br/>stratified for classification"]
    split --> cand["baseline + candidates<br/>Pipeline(preprocess → model) fitted on train"]
    cand --> sel["select by validation metric"]
    sel --> test["selected model on test split (once)"]
    test --> art["skops artifact + SHA-256"]
    art --> mlf["MLflow: parent run + child run per candidate"]
    mlf --> row["ml_models row (owner, version, schema, hash)"]
    row --> viz[ML chart specs]
    viz --> rep[ML report facts]
    rep --> nar[grounded narrative]
```

The same `MLService.train` serves `POST /api/v1/datasets/{id}/models` (explicit plan, no
LLM) and the workflow's `ml_trainer` node.

## 3. MLPlan (`ml-plan-v1`)

| Field | Values | Default |
|---|---|---|
| `plan_version` | `"ml-plan-v1"` | fixed |
| `task_type` | `classification` \| `regression` | required |
| `target_column` | a column name | required |
| `feature_columns` | 1–`ML_MAX_FEATURES` distinct column names, never the target | required |
| `model_families` | subset of the task's allowlist (below) | all families of the task |
| `split` | `test_size`, `validation_size` ∈ [0.1, 0.3]; `random_seed` ∈ [0, 2³¹−1] | 0.15 / 0.15 / `ML_RANDOM_SEED` |
| `preprocessing` | `numeric_imputation` median\|mean, `scale_numeric` bool, `categorical_imputation` constant\|most_frequent | median, true, constant |
| `evaluation.selection_metric` | classification: `f1_macro` \| `accuracy` \| `roc_auc`; regression: `rmse` \| `mae` \| `r2` | `f1_macro` / `rmse` |

Strict (`"5"` is not `5`), closed (`extra="forbid"`) and frozen. There is no field for
code, a class, an import, hyperparameters or a path; architecture tests check this for
the whole model tree. Unsupported tasks (clustering, forecasting, NLP, deep learning) are
refused by routing or as `cannot_plan`.

**Schema-aware validation** (`validation.py`, used by the graph *and* again by the service):
target and features exist; features are integer, float, boolean or text (dates and other
types are rejected: no date-part engineering yet); classification targets are text,
boolean or integer, regression targets numeric; identifier-like features (profile
`is_likely_id`) are rejected; text features above `ML_MAX_CATEGORIES` distinct values or
≥ 95% missing are rejected; classification targets with one class or more than
`ML_MAX_CLASSES` classes; feature/candidate counts within limits. Issues are structured
(`path`, `code`, `message`) and feed the bounded LLM repair loop.

## 4. Model families and the selection policy

| Task | Families (policy order) | Fixed hyperparameters |
|---|---|---|
| classification | `logistic_regression`, `random_forest_classifier`, `hist_gradient_boosting_classifier` | LR `max_iter=1000`; RF 100 trees, `max_depth=16`, `min_samples_leaf=2`; HGB `max_iter=200`, early stopping auto |
| regression | `linear_regression`, `random_forest_regressor`, `hist_gradient_boosting_regressor` | same limits |

`MODEL_REGISTRY` maps each enum value to a class imported in `estimators.py`; nothing is
looked up by name, and a plan cannot pass hyperparameters. These are small, explainable,
reliable families; the bounded depth/iterations keep time and artifact size predictable.

**Baseline policy:** a request without `model_families` trains every family of its
task. A **baseline** (majority class / training mean) is always fitted and scored on the
validation split for reference.

**Selection rule:** the candidate with the best **validation** value of the plan's
selection metric wins (highest, or lowest for RMSE/MAE); ties go to the earlier (simpler)
family. The **test split is used once**, for the selected model only, so the reported test
metrics are not selection-biased. If the metric is undefined for every candidate, the first
family is kept and a warning says so.

## 5. Data preparation and leakage prevention

1. Data is read through the same owner-scoped path as the analytical engine: the version is
   resolved by owner, its Parquet copy (key checked against the version prefix) is
   downloaded, and only the target and feature columns are read, in the training process
   (below), not in the API or worker process.
2. **Invalid target rule:** rows whose target is missing (and for regression NaN or ±∞) are
   removed and counted (`rows_dropped`, warning `ml_dropped_target_rows`). No other row is
   removed; missing *feature* values are imputed inside the pipeline.
3. Types are normalised identically for training and inference (`model_frame`): numeric →
   float64, boolean/text → string categories.
4. **Split before fitting anything.** Imputers, the scaler and the one-hot encoder live in
   one `Pipeline(preprocess → model)` and are fitted by `Pipeline.fit` on the training split
   only. A test asserts the fitted imputer median and scaler mean equal the *training*
   statistics, not the full data's. Unknown categories encode as all zeros
   (`handle_unknown="ignore"`).
5. The artifact is the complete fitted pipeline, so inference applies exactly the same
   transforms.

### Hard failures and warnings (documented thresholds)

| Check | Rule | Why this threshold |
|---|---|---|
| too few rows | < `ML_MIN_ROWS` (50) usable rows → `ML_TOO_FEW_ROWS` | below this, a 15% test split has fewer than 8 rows |
| single class / too many classes | 1 class → `ML_SINGLE_CLASS`; > `ML_MAX_CLASSES` (20) → `ML_TOO_MANY_CLASSES` | a numeric-looking target with many values is a regression task |
| small class | any class < `ML_MIN_CLASS_ROWS` (10) → `ML_CLASS_TOO_SMALL` | a stratified 15% test split needs at least one member per class |
| constant regression target | → `ML_CONSTANT_TARGET` | nothing to learn; R² undefined |
| target copy | a feature equal to the target on every row → `ML_TARGET_LEAKAGE` | unambiguous leakage |
| high cardinality | text feature > `ML_MAX_CATEGORIES` (50) → `ML_HIGH_CARDINALITY` | one-hot width and overfitting; no silent bucketing |
| mostly missing | feature ≥ 95% missing → `ML_MOSTLY_MISSING_FEATURE` | imputed values would dominate |
| matrix size | train rows × encoded width > `ML_MAX_MATRIX_CELLS` (20M) → `ML_MATRIX_TOO_LARGE` | deterministic memory proxy (~160 MB of float64) |
| suspected leakage | \|r\| ≥ 0.99 with a regression target, or a category that maps to one class on every row → warning `ml_suspected_leakage` | can be legitimate (a business rule), so it is flagged, not refused |
| missingness | feature ≥ 50% missing → warning | half the values imputed |
| constant feature | 1 distinct value → warning | carries no signal |
| train/test overlap | test rows identical (features + target) to training rows → warning | duplicates inflate test metrics |
| unseen categories | validation/test categories absent from training → warning | encoded as unknown |
| overfitting | train − validation > 0.15 (classification metric) or > 0.20 R² → warning | a conservative flag, not a verdict |
| near-perfect score | validation ≥ 0.99 (metric or R²) → warning | a common leakage symptom |
| baseline | selected model not better than the baseline → warning | the model adds nothing |
| convergence / undefined metrics | recorded as warnings | never silent |

## 6. Evaluation

| Task | Metrics (train, validation for every candidate; test for the selected model) |
|---|---|
| classification | accuracy, macro precision, macro recall, macro F1, ROC-AUC (binary, or one-vs-rest macro), confusion matrix (test) |
| regression | MAE, MSE, RMSE, R² |

Macro averages weigh every class equally, so a minority class cannot be ignored. An
undefined metric (ROC-AUC without every class in the split, R² with a constant target,
precision for a class never predicted) is `null` with a warning; nothing is replaced by 0.
Feature importance is **permutation importance** of the selected model on (≤ 2,000 rows of)
the validation split: the drop in macro-F1 / R² when a feature is shuffled (model-agnostic,
on original columns). It describes what the model relies on, not causes.

Results (`MLEvaluation`): task, target, features, rows total/used/dropped, split counts,
seed, class distribution, baseline, candidates, selected family, selection rule, test
metrics, confusion matrix, importance, warnings. Charts (data + validated specs):
confusion matrix (heatmap), metric comparison (bar), feature importance (bar), predicted vs
actual (scatter) and residual distribution (histogram).

## 7. MLflow (ADR-011)

| What | How |
|---|---|
| Server | `mlflow` Compose service (official image + psycopg 3 + boto3, non-root), UI on `http://localhost:${MLFLOW_PORT}` (5000) |
| Backend store | the `mlflow` database in the Compose PostgreSQL (separate from the app schema) |
| Artifacts | `s3://$AWS_S3_BUCKET/mlflow/` in the S3 emulator, **proxied by the server** (the API needs no S3 credentials for MLflow) |
| Experiment | `MLFLOW_EXPERIMENT_NAME` (`ai-data-analyst`) |
| Parent run | tags `ada.model_id`, `ada.owner_id`, `ada.dataset_id`, `ada.dataset_version_id`, `ada.workflow_id`, `ada.app_version`, `ada.plan_version`; params task, target, features, candidates, selected family, metric, seed, split sizes and counts, preprocessing; metrics `train_*`, `validation_*`, `test_*`, `baseline_validation_*` |
| Child runs | one per candidate (`mlflow.parentRunId`): family, fixed hyperparameters, train/validation metrics, fit time |
| Artifacts | `model/` (MLflow model: `MLmodel`, signature, `model.skops`, pinned requirements), `ml_plan.json`, `evaluation.json` |

The explicit `MlflowClient` is used (not the fluent API, whose global active run is unsafe
in a web server). Timeouts/retries: `MLFLOW_REQUEST_TIMEOUT_SECONDS` (30) and
`MLFLOW_MAX_RETRIES` (2). MLflow's own usage telemetry is disabled in every image
(`MLFLOW_DISABLE_TELEMETRY`, `DO_NOT_TRACK`). **Never sent:** API keys, passwords, tokens, prompts, LLM output,
dataset rows (no input example). Any client failure becomes `503 ML_TRACKING_UNAVAILABLE`
and no model row is stored.

**MLflow vs Langfuse:** MLflow records the *ML lifecycle* (parameters, metrics, model
artifacts, lineage to data versions); Langfuse records *LLM/agent behaviour*
(nodes, generations, tokens, latency, retries; metadata only, never prompts or completions).
A training run appears in both: the trace carries `mlflow_run_id` and the run carries
`ada.workflow_id` ([observability.md](observability.md#mlflow--langfuse)); neither replaces
the other.

## 8. Artifacts, ownership and inference

* **Format:** `mlflow.sklearn.save_model(..., serialization_format="skops")`, not pickle.
* **Integrity:** the SHA-256 of `model.skops` is stored in `ml_models` at training time and
  checked before every load (`MODEL_ARTIFACT_INTEGRITY` on mismatch).
* **Safe loading:** `skops.io.load` with *our* allowlist of types (tree structures, dtype):
  a crafted artifact referencing, for example, `os.system` is refused even with a matching
  hash (tested). The loaded object must be a `Pipeline`.
* **Size:** artifacts above `ML_MAX_MODEL_MB` are refused (`ML_MODEL_TOO_LARGE`).
* **Ownership:** `ml_models` rows (migration `0004`, immutable via trigger) hold owner,
  dataset, version, feature schema, class labels, metrics, the evaluation summary, the MLflow
  run reference and the artifact hash; every read is scoped by owner (foreign = 404).
  MLflow is never queried to decide access.
* **Inference** (`POST /api/v1/models/{id}/predictions`): owner-scoped lookup → rows must
  contain exactly the model's features with values of the right kind (null allowed) →
  the verified pipeline (kept in memory per process, least recently used evicted first:
  `ML_MODEL_CACHE_SIZE` models, 8 by default, 0 = load on every request; concurrent requests for a
  model not in memory share one download and integrity check) predicts → class plus per-class
  probabilities, or a number. At most `ML_MAX_PREDICTION_ROWS` (1,000) rows per request.
  A download cannot take longer than the MLflow timeout times its attempts plus a minute; a
  request waiting for a download past that answers `503 ML_TRACKING_UNAVAILABLE` instead of
  downloading the model again, and the next request may start one new download in place of
  the stuck one. A hanging download's thread cannot be killed, so it keeps its place: at most
  `ML_MAX_MODEL_LOADS` (2) downloads and checks run at once per process, hanging ones
  included, and a request that finds no free place waits for one within the same bound, then
  answers 503. A load that ends late is still verified before it is cached (tested with
  downloads held open by the test).

## 9. Resource limits

| Limit | Setting | Default | Enforcement |
|---|---|---|---|
| rows | `ML_MAX_ROWS` | 50,000 | checked from the version metadata before any download |
| features | `ML_MAX_FEATURES` | 50 | plan validation |
| candidates | `ML_MAX_CANDIDATES` | 3 | plan validation |
| categories per feature | `ML_MAX_CATEGORIES` | 50 | validation and data checks |
| training matrix | `ML_MAX_MATRIX_CELLS` | 20,000,000 | data checks |
| training time | `ML_TRAIN_TIMEOUT_SECONDS` | 120 | the training process is **killed** (`ML_TRAINING_TIMEOUT`) |
| training memory | `ML_MAX_MEMORY_MB` | 2,048 | `RLIMIT_DATA` in the training process (`ML_MEMORY_LIMIT`) |
| model size | `ML_MAX_MODEL_MB` | 50 | after serialisation |
| threads | `ML_THREADS` | 2 | `n_jobs`, BLAS/OpenMP pools capped with threadpoolctl |
| prediction rows | `ML_MAX_PREDICTION_ROWS` | 1,000 | per request |
| models in memory | `ML_MODEL_CACHE_SIZE` | 8 | per API process; more are loaded and verified again |
| model loads at once | `ML_MAX_MODEL_LOADS` | 2 | per process, hanging downloads included |
| training answer | four times `ML_MAX_MODEL_MB` plus 64 MiB | 264 MiB | read in pieces between the slot, cancellation and time checks; larger is refused unread (`ML_MODEL_TOO_LARGE`) |

Training runs in a separate process forked from a `forkserver` that preloads the training
module (no inherited threads or connections; native libraries are loaded before the memory
limit applies). Everything that holds the training data runs there: the parent downloads the
version's Parquet copy into its temporary directory; the child reads the target and feature
columns, prepares them and fits; the parent gets back the fitted pipeline, the outcome and 20
prepared rows for the model's signature, then saves the model and logs to MLflow. The child
has no network, database or storage access and reports failures as codes, never tracebacks.
It runs only while the request or job holds the training slot: a lost slot, a cancelled job
or a job past its deadline kills it at once
([security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)). Questions that train (`ml` jobs) run in a Celery worker with the
same runner and limits ([jobs.md](jobs.md)); the worker image puts `/app` on `PYTHONPATH` so
the training process can import the application. `POST /datasets/{id}/models` (an explicit
MLPlan) still trains synchronously in the request, bounded by the same limits.

## 10. Limitations

- Tabular supervised learning only; no forecasting, clustering, NLP or deep learning.
- Fixed hyperparameters and no cross-validation: one seeded split (documented, honest test
  metrics, but more variance than k-fold on small data).
- Date/timestamp columns are not usable as features yet.
- The selected model is fitted on the training split only (not refit on train + validation).
- Feature importance is permutation-based on the validation split: associative, not causal.
- MLflow runs are not deleted when a dataset is deleted (the app row cascades; MLflow
  cleanup is a later hardening task). The local MLflow server has no authentication and is
  bound to localhost (a cloud deployment must add authentication).
- The MLflow server's job system is switched off (`MLFLOW_SERVER_ENABLE_JOB_EXECUTION` and
  `MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS` are `false` in its image). MLflow 3 starts it by
  default for its GenAI features (LLM evaluation, scorers, prompt optimisation): a job runner
  and seven queue consumers, each a Python process, about 1.3 GiB in all (1,734 MiB idle
  before, 360 MiB after). Tracking, artifacts, model downloads and the UI do not use it.
