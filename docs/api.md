# API

> **Status:** implemented: `/health`, `/ready`, `/api/v1/auth/*`, `/api/v1/datasets/*`, the
> analytical engine (`/api/v1/datasets/{id}/query`), background jobs (`/api/v1/datasets/{id}/jobs`,
> `/api/v1/jobs/*`) and the ML endpoints (`/api/v1/datasets/{id}/models`, `/api/v1/models/*`).
> Endpoints marked *planned* in section 7 do not exist yet. The live, authoritative spec is at
> `/docs` (Swagger UI) and `/openapi.json` (served unless `APP_ENV=production`; override with
> `API_DOCS_ENABLED`).

## 1. Conventions

- Base path: `/api/v1`. Health endpoints are unversioned.
- Auth: `Authorization: Bearer <access_token>` (JWT) on all `/api/v1` routes except register/login.
- JSON everywhere except upload (`multipart/form-data`).
- IDs are UUIDs. Timestamps are ISO-8601 UTC.
- Lists are paginated with `?limit=` (default 20, max 100) and `?offset=`, and return
  `{items, total, limit, offset}`.
- Every response carries an `X-Request-ID` header.

## 2. Error format

All errors, including validation and unexpected errors, use one shape:

```json
{
  "error": {
    "code": "DATASET_NOT_FOUND",
    "message": "Dataset not found.",
    "request_id": "0b6f4c1e-…",
    "details": null
  }
}
```

`details` is used only for request validation errors (field paths and messages). Stack
traces are never returned.

| HTTP | Code | When |
|---|---|---|
| 400 | `BAD_REQUEST` | semantically invalid request |
| 401 | `UNAUTHORIZED` | missing, malformed, forged or expired token, or a token for a deleted user (+ `WWW-Authenticate: Bearer`) |
| 401 | `INVALID_CREDENTIALS` | login failed; identical for unknown email and wrong password |
| 403 | `FORBIDDEN` | authenticated but not allowed |
| 403 | `USER_INACTIVE` | the account is disabled (login only reports this after a correct password) |
| 400 | `BAD_REQUEST` | e.g. `name`/`description` sent together with `dataset_id` on upload |
| 404 | `NOT_FOUND`, `DATASET_NOT_FOUND`, `DATASET_VERSION_NOT_FOUND`, `JOB_NOT_FOUND`, `MODEL_NOT_FOUND` | missing **or owned by another user** |
| 409 | `EMAIL_ALREADY_REGISTERED`, `JOB_NOT_FINISHED`, `JOB_NOT_CANCELLABLE` | conflict with current state |
| 409 | `DATASET_QUOTA_REACHED`, `DATASET_VERSION_QUOTA_REACHED` | `DATASET_MAX_PER_USER` / `DATASET_MAX_VERSIONS` reached; `details` names the limit |
| 413 | `FILE_TOO_LARGE`, `PAYLOAD_TOO_LARGE` | upload over `MAX_UPLOAD_SIZE_MB`; any other body over 1 MiB |
| 415 | `UNSUPPORTED_FILE_TYPE` | not CSV/XLSX |
| 422 | `VALIDATION_ERROR`, `EMPTY_DATASET`, `MALFORMED_DATASET`, `DATASET_LIMIT_EXCEEDED` | body/file failed validation; too many rows/columns |
| 422 | `INVALID_ANALYSIS_PLAN` | plan invalid for the dataset's schema; `details` = `[{path, code, message}]` |
| 422 | `RESULT_TOO_LARGE`, `QUERY_TIMEOUT`, `QUERY_RESOURCE_LIMIT`, `QUERY_EXECUTION_FAILED` | analysis limits exceeded, or a runtime failure such as overflow |
| 429 | `RATE_LIMITED`, `TOO_MANY_LOGIN_ATTEMPTS` | a request budget or the failed-login limit; `Retry-After` header and `details.retry_after_seconds` |
| 429 | `TOO_MANY_ACTIVE_JOBS`, `LLM_USAGE_LIMIT_EXCEEDED` | too many unfinished jobs (`details.max_active_jobs`); the account's daily language-model limit (real providers only) |
| 500 | `INTERNAL_ERROR`, `DATASET_DATA_UNAVAILABLE` | unexpected; a version's stored Parquet is missing or unreadable. Details only in the logs, by `request_id` |
| 503 | `SERVICE_UNAVAILABLE`, `STORAGE_UNAVAILABLE`, `JOB_QUEUE_UNAVAILABLE`, `ML_UNAVAILABLE`, `JOB_RESULT_UNAVAILABLE`, `SERVER_BUSY` | dependency down (readiness); object storage unreachable; no job queue / ML configured; a stored result unreadable; `SERVER_BUSY`: every slot for this kind of operation (upload, query, training) stayed busy for 30 s, the slots could not be reached for 5 s, or the operation's slot was lost while it ran (`details.operation`, `details.retry_after_seconds`, `Retry-After`; see [security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)) |

## 3. Authentication

1. `POST /api/v1/auth/register` with `{"email", "password"}`. The password must be 12–128 characters.
   Unknown fields are rejected (`422`), so a client cannot set `is_active`.
2. `POST /api/v1/auth/login` with the same body returns
   `{"access_token": "<jwt>", "token_type": "bearer", "expires_in": 1800}`.
3. Send `Authorization: Bearer <jwt>` on every other `/api/v1` request. In Swagger UI, use **Authorize**.
4. Repeated failed logins are throttled (`429 TOO_MANY_LOGIN_ATTEMPTS` with `Retry-After`, even
   for a correct password until the window passes); registrations are limited per client
   address. Limits and settings: [security.md](security.md#6-rate-limits-and-quotas).

Every `/api/` response carries `Cache-Control: no-store`, `Pragma: no-cache` and
`X-Content-Type-Options: nosniff`. List endpoints accept `offset` up to 1,000,000.

Access tokens are HS256 JWTs with the claims `sub` (user id), `type=access`, `iat`, `nbf`, `exp`,
`iss`, `aud` and `jti`. All claims are required and checked on every request. There is no refresh
token in v1: the client logs in again after `expires_in` seconds (default 30 min, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`).

**Authorization rule:** resources are scoped to their owner in the repository layer.
Another user's resource returns `404`, exactly as if it did not exist.

```bash
curl -X POST localhost:8000/api/v1/auth/register -H 'Content-Type: application/json' \
     -d '{"email":"analyst@example.com","password":"correct-horse-battery-staple"}'
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/login -H 'Content-Type: application/json' \
     -d '{"email":"analyst@example.com","password":"correct-horse-battery-staple"}' | jq -r .access_token)
curl localhost:8000/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

## 4. Datasets

`POST /api/v1/datasets/upload` (multipart/form-data):

| Field | Required | Notes |
|---|---|---|
| `file` | yes | `.csv` (UTF-8) or `.xlsx`, ≤ `MAX_UPLOAD_SIZE_MB` (default 50) |
| `name` | no | ≤ 200 chars; defaults to the file name without its extension. New datasets only |
| `description` | no | ≤ 2000 chars. New datasets only |
| `dataset_id` | no | add an immutable **new version** to one of *your* datasets (404 otherwise) |

Returns `201 {"dataset": {...}, "version": {...}}`. The version includes the column schema
(normalised `name`, original `source_name`, Arrow `dtype`) and the profile (see
[data-pipeline.md](data-pipeline.md#6-profiling)). Object-storage keys are never exposed.

```bash
curl -X POST localhost:8000/api/v1/datasets/upload -H "Authorization: Bearer $TOKEN" \
     -F "file=@sample_data/sales.csv;type=text/csv" -F "description=Demo sales"
curl localhost:8000/api/v1/datasets -H "Authorization: Bearer $TOKEN"
```

## 5. Analytical engine

`POST /api/v1/datasets/{dataset_id}/query` with body `{"version_id"?: "<uuid>", "plan": {...}}`
runs a structured **AnalysisPlan** (no SQL is accepted) and returns
`{columns, rows, row_count, truncated, row_limit, query: {sql, parameters}, execution}`;
each column is `{name, type, unit}`, where `unit` is `"percent"` for engine-computed
percentages (shares, growth, percent ratios) and `null` otherwise.
DSL reference, semantics, limits and examples: [analytics-engine.md](analytics-engine.md).

## 6. Background jobs

A natural-language question is submitted as a **job** and answered by a worker running the
LangGraph workflow ([jobs.md](jobs.md)). The request never runs the workflow.

`POST /api/v1/datasets/{dataset_id}/jobs` with
`{"job_type": "analysis" | "ml", "question": "...", "version_id"?: "<uuid>"}` → **202** with the
job and `Location: /api/v1/jobs/{id}`. The job type must match the question: intent routing
still classifies it, and an `ml` question in an `analysis` job (or the reverse) fails with
`JOB_TYPE_MISMATCH` before any data is read. The version is pinned at submission (latest if
omitted). Submission errors: `404` dataset/version (or another user's), `422` body
(`VALIDATION_ERROR`, unknown `job_type`, extra fields), `503` `JOB_QUEUE_UNAVAILABLE` (no broker
configured), `ML_UNAVAILABLE` (an `ml` job without the LLM planner or MLflow),
`STORAGE_UNAVAILABLE`.

Job: `{id, job_type, status, dataset_id, dataset_version_id, workflow_id, retry_count,
cancellation_requested, error_code, error_message, result_available, model_id, mlflow_run_id,
created_at, started_at, completed_at}`. `status` is `queued`, `running`, `succeeded`,
`failed` or `cancelled`. A job does not include the question text (the jobs table stores no
content); a succeeded job's question is in `outcome.result.report_data.question`.

| Method | Path | Success | Notes |
|---|---|---|---|
| GET | `/api/v1/jobs` | 200 | own jobs, newest first; `status`, `dataset_id`, `limit`, `offset` |
| GET | `/api/v1/jobs/{job_id}` | 200 | poll until `succeeded` / `failed` / `cancelled` |
| POST | `/api/v1/jobs/{job_id}/cancel` | 200 / 202 | queued → cancelled (200); running → cancellation requested (202); finished → `409 JOB_NOT_CANCELLABLE` |
| GET | `/api/v1/jobs/{job_id}/result` | 200 | `{job, outcome}`; `409 JOB_NOT_FINISHED` while queued/running; `503 JOB_RESULT_UNAVAILABLE` if the stored result is missing or corrupt |

`outcome.result` (succeeded): `{workflow_id, status, intent, route, planner, planning_attempts,
analysis_plan, validation, analysis_result, ml_plan, ml_result, ml_visualizations,
visualization_spec, report_data, warnings, steps, llm_calls}`. An ML question takes the `ml`
route: `ml_plan` is the validated MLPlan, `ml_result` the training/evaluation result (same shape
as `POST /datasets/{id}/models`), `ml_visualizations` the chart specs with their data, and
`report_data.kind` is `"ml"`. `report_data.narrative` is the grounding-checked explanation
(`source: llm | fact_only`), and `llm_calls` lists every LLM call's provider, model, prompt
version, attempt, status, latency and token usage. With the default offline provider
(`LLM_PROVIDER=fake`) only the registered example questions are understood (see
[agents.md](agents.md#36-registered-demo-questions)).

`outcome.failure` (failed): `{workflow_id, status, kind, code, message, node, issues,
analysis_plan, ml_plan, steps, llm_calls}` with the workflow's code: `UNSUPPORTED_REQUEST`,
`INTENT_NOT_RECOGNIZED`, `INVALID_ANALYSIS_PLAN`, `PLANNING_ATTEMPTS_EXHAUSTED`,
`LLM_SCHEMA_MISMATCH`, `LLM_MALFORMED_OUTPUT`, `LLM_REFUSED`, `JOB_TYPE_MISMATCH`, engine codes
(`RESULT_TOO_LARGE`, ...), ML codes (section 6b), provider codes (`LLM_UNAVAILABLE`, `LLM_TIMEOUT`, ... after bounded
retries), `JOB_TIMED_OUT`. Internal and not-found failures carry only code, message and
workflow id. `outcome` is `null` when the workflow never ran; the job's `error_code` then says
why: `JOB_CANCELLED`, `JOB_QUEUE_TIMEOUT`, `JOB_WORKER_LOST`, `JOB_TIMED_OUT`,
`JOB_INPUT_UNAVAILABLE`, `JOB_RESULT_UNAVAILABLE`, `JOB_EXECUTION_FAILED`.

```bash
curl -X POST "$API/api/v1/datasets/$DATASET_ID/jobs" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"job_type": "analysis", "question": "total revenue by category"}'
curl "$API/api/v1/jobs/$JOB_ID" -H "Authorization: Bearer $TOKEN"
curl "$API/api/v1/jobs/$JOB_ID/result" -H "Authorization: Bearer $TOKEN"
```

## 6b. ML models

Training takes an explicit **MLPlan** ([ml-pipeline.md](ml-pipeline.md#3-mlplan-ml-plan-v1)); no
code, class names or hyperparameters are accepted.

```bash
curl -X POST "$API/api/v1/datasets/$DATASET_ID/models" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"plan": {"task_type": "classification", "target_column": "churned",
       "feature_columns": ["tenure_months", "plan", "contract", "monthly_charges"]}}'
```

→ `201 {model_id, dataset_id, version_id, version_number, plan, evaluation{split, baseline,
candidates[], selected_family, selection_rule, test_metrics, confusion_matrix,
feature_importance, warnings, ...}, charts[], tracking{experiment_id, run_id}, duration_ms}`.

`POST /api/v1/models/{model_id}/predictions` with `{"rows": [{feature: value, ...}]}` (exactly the
model's features; null allowed; at most `ML_MAX_PREDICTION_ROWS`) → `{model_id, task_type,
target_column, model_family, predictions[{prediction, probabilities?}]}`.

| Code | Status | When |
|---|---|---|
| `VALIDATION_ERROR` | 422 | body or MLPlan structure (unknown enum, extra field, bad split) |
| `INVALID_ML_PLAN` | 422 | columns/types/limits do not fit the dataset (`details` = issues) |
| `ML_TOO_FEW_ROWS`, `ML_SINGLE_CLASS`, `ML_TOO_MANY_CLASSES`, `ML_CLASS_TOO_SMALL`, `ML_CONSTANT_TARGET`, `ML_TARGET_LEAKAGE`, `ML_HIGH_CARDINALITY`, `ML_MOSTLY_MISSING_FEATURE` | 422 | the data cannot support the task |
| `ML_TOO_MANY_ROWS`, `ML_MATRIX_TOO_LARGE`, `ML_TRAINING_TIMEOUT`, `ML_MEMORY_LIMIT`, `ML_MODEL_TOO_LARGE` | 422 | a resource limit |
| `INVALID_PREDICTION_INPUT` | 422 | prediction rows do not match the feature schema |
| `DATASET_NOT_FOUND`, `MODEL_NOT_FOUND` | 404 | missing or another user's |
| `MODEL_ARTIFACT_INTEGRITY`, `MODEL_ARTIFACT_UNAVAILABLE`, `ML_TRAINING_FAILED` | 500 | tampered/unreadable artifact, unexpected training failure |
| `ML_TRACKING_NOT_CONFIGURED`, `ML_TRACKING_UNAVAILABLE` | 503 | no MLflow URL / MLflow unreachable |

## 7. Endpoints

| Method | Path | Success | Description |
|---|---|---|---|
| GET | `/health` | 200 | liveness |
| GET | `/ready` | 200 / 503 | readiness (database, object storage) |
| POST | `/api/v1/auth/register` | 201 | create user `{email, password}` |
| POST | `/api/v1/auth/login` | 200 | `{access_token, token_type, expires_in}` |
| GET | `/api/v1/auth/me` | 200 | current user |
| POST | `/api/v1/datasets/upload` | 201 | multipart `file`, optional `name`, `description`; `dataset_id` to add a new version |
| GET | `/api/v1/datasets` | 200 | list own datasets |
| GET | `/api/v1/datasets/{dataset_id}` | 200 | dataset + versions (newest first) + latest version detail |
| GET | `/api/v1/datasets/{dataset_id}/versions/{version_id}` | 200 | one version: schema + profile |
| DELETE | `/api/v1/datasets/{dataset_id}` | 204 | delete metadata, stored objects and the dataset's jobs |
| POST | `/api/v1/datasets/{dataset_id}/query` | 200 | run an AnalysisPlan on the latest (or given) version (engine only) |
| POST | `/api/v1/datasets/{dataset_id}/jobs` | **202** | submit a question as an `analysis` or `ml` job |
| GET | `/api/v1/jobs` | 200 | own jobs (`status`, `dataset_id`, `limit`, `offset`) |
| GET | `/api/v1/jobs/{job_id}` | 200 | job status |
| POST | `/api/v1/jobs/{job_id}/cancel` | 200 / 202 | cancel (queued: at once; running: at the next workflow step) |
| GET | `/api/v1/jobs/{job_id}/result` | 200 / 409 | the workflow result or failure details |
| POST | `/api/v1/datasets/{dataset_id}/models` | 201 | train and evaluate models from an MLPlan (synchronous, bounded by the training time limit) |
| GET | `/api/v1/models` | 200 | own trained models (`limit`, `offset`) |
| GET | `/api/v1/models/{model_id}` | 200 | plan, feature schema, evaluation, MLflow run reference |
| POST | `/api/v1/models/{model_id}/predictions` | 200 | deterministic inference with the verified artifact |
| GET | `/api/v1/reports/{report_id}` | 200 | *planned*: report content + artifact links |
| GET | `/api/v1/artifacts/{artifact_id}/download` | 200 / 307 | *planned*: stream or presigned redirect (for the frontend) |

The two "supports the frontend" endpoints are small additions to the brief's list. The UI
needs them to show the current user and to display charts without exposing the bucket.

## 8. Job status lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: POST /datasets/{id}/jobs
    queued --> running: a worker claims it
    queued --> cancelled: cancel
    queued --> failed: never started (queue timeout)
    running --> succeeded: result stored
    running --> failed: permanent error / retries exhausted / time limit / lost worker
    running --> cancelled: cancellation observed
    running --> queued: transient failure, bounded retry
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

Details: [jobs.md](jobs.md#3-job-lifecycle-state-machine).
