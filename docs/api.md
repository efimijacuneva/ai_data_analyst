# API

> **Status:** Contract design (Phase 0). `/health` and `/ready` are implemented (Phase 1). Each endpoint lists its implementing phase.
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
| 401 | `UNAUTHORIZED` | missing/invalid/expired token, bad credentials |
| 403 | `FORBIDDEN` | authenticated but not allowed (e.g. inactive user) |
| 404 | `NOT_FOUND`, `DATASET_NOT_FOUND`, `ANALYSIS_NOT_FOUND`, `MODEL_NOT_FOUND`, `REPORT_NOT_FOUND` | missing **or owned by another user** |
| 409 | `EMAIL_ALREADY_REGISTERED`, `ANALYSIS_NOT_COMPLETED` | conflict with current state |
| 413 | `FILE_TOO_LARGE` | upload exceeds limit |
| 415 | `UNSUPPORTED_FILE_TYPE` | not CSV/XLSX |
| 422 | `VALIDATION_ERROR`, `EMPTY_DATASET`, `MALFORMED_DATASET` | body/file failed validation |
| 429 | `RATE_LIMITED` | too many requests |
| 500 | `INTERNAL_ERROR` | unexpected. Details only in the logs, by `request_id` |
| 503 | `SERVICE_UNAVAILABLE` | dependency down (readiness) |

## 3. Endpoints

| Method | Path | Success | Description | Phase |
|---|---|---|---|---|
| GET | `/health` | 200 | liveness | 1 |
| GET | `/ready` | 200 / 503 | readiness (DB, and later Redis/S3) | 1 |
| POST | `/api/v1/auth/register` | 201 | create user `{email, password}` | 2 |
| POST | `/api/v1/auth/login` | 200 | `{access_token, token_type, expires_in}` | 2 |
| GET | `/api/v1/auth/me` | 200 | current user (supports the frontend) | 2 |
| POST | `/api/v1/datasets/upload` | 201 | multipart `file`, optional `name`, `description`; `dataset_id` to add a new version | 3 |
| GET | `/api/v1/datasets` | 200 | list own datasets | 3 |
| GET | `/api/v1/datasets/{dataset_id}` | 200 | dataset + versions + latest profile | 3 |
| DELETE | `/api/v1/datasets/{dataset_id}` | 204 | delete metadata and stored objects | 3 |
| POST | `/api/v1/analyses` | **202** | `{dataset_id, dataset_version_id?, question}` → `{analysis_id, status: "queued"}` | 5 / 9 |
| GET | `/api/v1/analyses` | 200 | history (filter by dataset, status) | 5 |
| GET | `/api/v1/analyses/{analysis_id}` | 200 | analysis details + steps | 5 |
| GET | `/api/v1/analyses/{analysis_id}/status` | 200 | `{status, current_step, error}` (cheap, for polling) | 5 |
| GET | `/api/v1/analyses/{analysis_id}/result` | 200 / 409 | answer, tables, chart and report links | 5 |
| GET | `/api/v1/models` | 200 | own trained models | 7 |
| GET | `/api/v1/models/{model_id}` | 200 | model metadata, metrics, MLflow references | 7 |
| GET | `/api/v1/reports/{report_id}` | 200 | report content + artifact links | 5 |
| GET | `/api/v1/artifacts/{artifact_id}/download` | 200 / 307 | stream or presigned redirect (supports the frontend) | 5 |

The two "supports the frontend" endpoints are small additions to the brief's list. The UI
needs them to show the current user and to display charts without exposing the bucket.

## 4. Analysis status lifecycle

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
