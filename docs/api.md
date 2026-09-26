# API

> **Status:** Contract design (Phase 0). Implemented so far: `/health`, `/ready` (Phase 1),
> `/api/v1/auth/*` (Phase 2), `/api/v1/datasets/*` (Phase 3), the analytical engine's
> `/api/v1/datasets/{id}/query` (Phase 4) and the agent workflow's
> `/api/v1/datasets/{id}/workflow` (Phases 5–7) and the ML endpoints `/api/v1/datasets/{id}/models`
> and `/api/v1/models/*` (Phase 7). Each endpoint lists its implementing phase.
> Once the backend runs, the live, authoritative spec is at `/docs` (Swagger UI) and
> `/openapi.json`.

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
| 404 | `NOT_FOUND`, `DATASET_NOT_FOUND`, `DATASET_VERSION_NOT_FOUND`, `ANALYSIS_NOT_FOUND`, `MODEL_NOT_FOUND`, `REPORT_NOT_FOUND` | missing **or owned by another user** |
| 409 | `EMAIL_ALREADY_REGISTERED`, `ANALYSIS_NOT_COMPLETED` | conflict with current state |
| 413 | `FILE_TOO_LARGE`, `PAYLOAD_TOO_LARGE` | upload over `MAX_UPLOAD_SIZE_MB`; any other body over 1 MiB |
| 415 | `UNSUPPORTED_FILE_TYPE` | not CSV/XLSX |
| 422 | `VALIDATION_ERROR`, `EMPTY_DATASET`, `MALFORMED_DATASET`, `DATASET_LIMIT_EXCEEDED` | body/file failed validation; too many rows/columns |
| 422 | `INVALID_ANALYSIS_PLAN` | plan invalid for the dataset's schema; `details` = `[{path, code, message}]` |
| 422 | `RESULT_TOO_LARGE`, `QUERY_TIMEOUT`, `QUERY_RESOURCE_LIMIT`, `QUERY_EXECUTION_FAILED` | analysis limits exceeded, or a runtime failure such as overflow |
| 429 | `RATE_LIMITED` | too many requests |
| 500 | `INTERNAL_ERROR`, `DATASET_DATA_UNAVAILABLE` | unexpected; a version's stored Parquet is missing or unreadable. Details only in the logs, by `request_id` |
| 503 | `SERVICE_UNAVAILABLE`, `STORAGE_UNAVAILABLE` | dependency down (readiness); object storage unreachable |

## 3. Authentication (Phase 2)

1. `POST /api/v1/auth/register` with `{"email", "password"}`. The password must be 12–128 characters.
   Unknown fields are rejected (`422`), so a client cannot set `is_active`.
2. `POST /api/v1/auth/login` with the same body returns
   `{"access_token": "<jwt>", "token_type": "bearer", "expires_in": 1800}`.
3. Send `Authorization: Bearer <jwt>` on every other `/api/v1` request. In Swagger UI, use **Authorize**.

Access tokens are HS256 JWTs with the claims `sub` (user id), `type=access`, `iat`, `nbf`, `exp`,
`iss`, `aud` and `jti`. All claims are required and checked on every request. There is no refresh
token in v1: the client logs in again after `expires_in` seconds (default 30 min, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`).

**Authorization rule (all phases):** resources are scoped to their owner in the repository layer.
Another user's resource returns `404`, exactly as if it did not exist.

```bash
curl -X POST localhost:8000/api/v1/auth/register -H 'Content-Type: application/json' \
     -d '{"email":"analyst@example.com","password":"correct-horse-battery-staple"}'
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/login -H 'Content-Type: application/json' \
     -d '{"email":"analyst@example.com","password":"correct-horse-battery-staple"}' | jq -r .access_token)
curl localhost:8000/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

## 4. Datasets (Phase 3)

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

## 5. Analytical engine (Phase 4)

`POST /api/v1/datasets/{dataset_id}/query` with body `{"version_id"?: "<uuid>", "plan": {...}}`
runs a structured **AnalysisPlan** (no SQL is accepted) and returns
`{columns, rows, row_count, truncated, row_limit, query: {sql, parameters}, execution}`.
DSL reference, semantics, limits and examples: [analytics-engine.md](analytics-engine.md).

## 6. Agent workflow (Phases 5–7)

`POST /api/v1/datasets/{dataset_id}/workflow` with `{"question": "...", "version_id"?: "<uuid>"}`
runs the LangGraph workflow synchronously and returns
`{workflow_id, status, intent, route, planner, planning_attempts, analysis_plan, validation,
analysis_result, ml_plan, ml_result, ml_visualizations, visualization_spec, report_data,
warnings, steps, llm_calls}`. An ML request ("predict churn") takes the `ml` route: `ml_plan`
is the validated MLPlan, `ml_result` the training/evaluation result (same shape as
`POST /datasets/{id}/models`), `ml_visualizations` the chart specs with their data, and
`report_data.kind` is `"ml"`.
`report_data.narrative` is the grounding-checked explanation (`source: llm | fact_only`), and
`llm_calls` lists every LLM call's provider, model, prompt version, attempt, status, latency and
token usage. With the default offline provider (`LLM_PROVIDER=fake`) only the registered example
questions are understood (see [agents.md](agents.md#36-registered-demo-questions)); with a real
provider any descriptive question about the dataset can be planned.
Failures: `422` `UNSUPPORTED_REQUEST` / `INTENT_NOT_RECOGNIZED` / `INVALID_ANALYSIS_PLAN` /
`PLANNING_ATTEMPTS_EXHAUSTED` / `LLM_MALFORMED_OUTPUT` / `LLM_REFUSED` / `PLAN_NOT_STRUCTURED` /
`INVALID_REQUEST` / engine codes, with `details` = `{workflow_id, status, node, issues,
analysis_plan, steps, llm_calls}`; `502`/`503`/`504` for LLM provider failures
(`LLM_REQUEST_FAILED`, `LLM_UNAVAILABLE`, `LLM_RATE_LIMITED`, `LLM_AUTHENTICATION_FAILED`,
`LLM_NOT_CONFIGURED`, `LLM_TIMEOUT`); ML route codes as in section 6b; `404` for missing or
foreign datasets (no details); `500` exposes only the workflow id.

## 6b. ML models (Phase 7)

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

| Method | Path | Success | Description | Phase |
|---|---|---|---|---|
| GET | `/health` | 200 | liveness | 1 |
| GET | `/ready` | 200 / 503 | readiness (DB, and later Redis/S3) | 1 |
| POST | `/api/v1/auth/register` | 201 | create user `{email, password}` | 2 |
| POST | `/api/v1/auth/login` | 200 | `{access_token, token_type, expires_in}` | 2 |
| GET | `/api/v1/auth/me` | 200 | current user (supports the frontend) | 2 |
| POST | `/api/v1/datasets/upload` | 201 | multipart `file`, optional `name`, `description`; `dataset_id` to add a new version | 3 |
| GET | `/api/v1/datasets` | 200 | list own datasets | 3 |
| GET | `/api/v1/datasets/{dataset_id}` | 200 | dataset + versions (newest first) + latest version detail | 3 |
| GET | `/api/v1/datasets/{dataset_id}/versions/{version_id}` | 200 | one version: schema + profile | 3 |
| DELETE | `/api/v1/datasets/{dataset_id}` | 204 | delete metadata and stored objects | 3 |
| POST | `/api/v1/datasets/{dataset_id}/query` | 200 | run an AnalysisPlan on the latest (or given) version (engine only) | 4 |
| POST | `/api/v1/datasets/{dataset_id}/workflow` | 200 | run the LangGraph workflow for a question (analysis or ML route, grounded narrative) | 5–7 |
| POST | `/api/v1/datasets/{dataset_id}/models` | 201 | train and evaluate models from an MLPlan (synchronous until Phase 9) | 7 |
| POST | `/api/v1/analyses` | **202** | `{dataset_id, dataset_version_id?, question}` → `{analysis_id, status: "queued"}` | 5 / 9 |
| GET | `/api/v1/analyses` | 200 | history (filter by dataset, status) | 5 |
| GET | `/api/v1/analyses/{analysis_id}` | 200 | analysis details + steps | 5 |
| GET | `/api/v1/analyses/{analysis_id}/status` | 200 | `{status, current_step, error}` (cheap, for polling) | 5 |
| GET | `/api/v1/analyses/{analysis_id}/result` | 200 / 409 | answer, tables, chart and report links | 5 |
| GET | `/api/v1/models` | 200 | own trained models (`limit`, `offset`) | 7 |
| GET | `/api/v1/models/{model_id}` | 200 | plan, feature schema, evaluation, MLflow run reference | 7 |
| POST | `/api/v1/models/{model_id}/predictions` | 200 | deterministic inference with the verified artifact | 7 |
| GET | `/api/v1/reports/{report_id}` | 200 | report content + artifact links | 5 |
| GET | `/api/v1/artifacts/{artifact_id}/download` | 200 / 307 | stream or presigned redirect (supports the frontend) | 5 |

The two "supports the frontend" endpoints are small additions to the brief's list. The UI
needs them to show the current user and to display charts without exposing the bucket.

## 8. Analysis status lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: POST /analyses
    queued --> running: worker picks up
    running --> completed: report persisted
    running --> failed: non-retryable error / retries exhausted
    running --> queued: transient failure, retry scheduled
    completed --> [*]
    failed --> [*]
```
