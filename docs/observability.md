# Observability

> **Status:** Structured logging, request IDs and health endpoints are **implemented** (Phase 1;
> readiness covers object storage since Phase 3).
> MLflow experiment tracking is implemented (Phase 7). Langfuse follows in Phase 8 and
> CloudWatch in Phase 12.

Three signals, each answering a different question:

| Signal | Tool | Question it answers |
|---|---|---|
| Structured logs | Python logging, JSON output, CloudWatch in AWS | What happened in this request/task, and why did it fail? |
| LLM/agent traces | Langfuse | What did the agent decide, which LLM calls and tools ran, how long did they take, and how many tokens and how much money did they cost? |
| ML experiments | MLflow | Which model was trained on which data, with which params, and how well did it perform? |

## 1. Structured logging (Phase 1)

- JSON lines to stdout. Docker and CloudWatch collect stdout, so the app never manages log files.
- Context propagated with `contextvars` and attached to every log line:
  `request_id`, `user_id`, `dataset_id`, `analysis_id`, `step`, `duration_ms`.
- `request_id` comes from an inbound `X-Request-ID` header (validated) or is generated. It is
  returned in the response header and passed to Celery tasks, so API and worker logs correlate.
- **Redaction:** a logging filter drops or masks keys such as `password`, `token`,
  `authorization`, `secret`, `api_key` and `aws_secret_access_key`. Request bodies and dataset
  contents are never logged.
- `user_id` is added to the access-log line of every authenticated request. It is set by the
  auth dependency through `request.state`. Auth events (`user_registered`, `login_failed` with a
  `reason`, `login_succeeded`, `token_rejected`) identify users by id only, never by email.
- Dataset events (`dataset_version_created`, `dataset_deleted`, `profiling_failed`,
  `storage_error`, `orphaned_objects`, `request_body_too_large`) carry ids, shape and sizes,
  **never cell values or file names**. Parser and profiler failures are logged by exception type only.
- `analysis_executed` (Phase 4) logs dataset/version ids, mode, operation count, columns
  loaded, rows returned, truncation and duration: **never the plan's values, the SQL or
  result data**. DuckDB errors are logged by exception type only.
- Agent workflow (Phase 5): `workflow_node_completed` (workflow id, dataset id, node, status,
  duration), `workflow_node_failed` (exception type only) and `workflow_completed` (status,
  planner, attempts, node count, error code, duration). **Never the question text**, plan values
  or results. Each workflow response also carries `steps` with per-node timings.
- LLM calls (Phase 6): `llm_call_completed` per call (success or failure) with task
  (`route`/`plan`/`report`), provider, model, prompt version, attempt, status, error code,
  latency and `usage {input, output, total}` tokens as reported by the provider (`null` when it
  reports none). `workflow_completed` adds the intent, the number of LLM calls and
  `llm_usage_total`; `application_startup` logs the planner mode, provider and model. The same
  `LLMCallRecord`s are returned in the workflow response (`llm_calls`) and in failure details.
  **Intentionally not logged:** prompts, completions, the question, plan or result values, API
  keys and authorization headers. The `anthropic`, `openai`, `httpx`, `httpx2`, `httpcore` and
  `httpcore2` loggers are pinned to WARNING whatever `LOG_LEVEL` is, so SDK debug output (which
  includes request details) never reaches the logs.
- ML (Phase 7): `ml_training_completed` (model id, dataset/version ids, task, selected
  family, candidate/row/feature/warning counts, MLflow run id, duration),
  `ml_prediction_completed` (model id, row count), `ml_training_timeout`,
  `ml_training_process_died`, `ml_training_failed` (exception type only),
  `mlflow_logging_failed` / `mlflow_download_failed` (exception type only). **Never logged:**
  feature values, predictions, target values or MLflow error text.
- Database errors: SQLAlchemy runs with `hide_parameters=True`, and PostgreSQL `DETAIL:` lines
  (which contain row values) are replaced with `[REDACTED]` in every formatted traceback.
- Errors: full stack traces go to the logs (internal). Clients get only
  `{error: {code, message}}` and the `request_id` (see [api.md](api.md)).

## 2. Langfuse (Phase 8)

### Trace hierarchy

One trace per analysis. The trace id is stored on the `analyses` row, so the UI and support
can jump from an analysis to its trace.

```mermaid
flowchart TD
    T["Trace: analysis {analysis_id}<br/>user_id, dataset_version_id, question"]
    T --> S1[Span: load_context]
    T --> S2[Span: orchestrator]
    S2 --> G1["Generation: intent + plan<br/>model, prompt, tokens, cost, latency"]
    T --> S3[Span: analysis_agent]
    S3 --> G2[Generation: analysis plan]
    S3 --> V1[Span: tool validate_plan]
    S3 --> X1["Span: tool duckdb_execute<br/>rows, duration"]
    T --> S4[Span: visualization_agent]
    S4 --> X2[Span: tool render_chart]
    T --> S5[Span: report_agent]
    S5 --> G3[Generation: final answer]
    S5 --> V2[Span: grounding_check]
    T --> SC["Scores: grounded, task_success<br/>and eval scores (offline)"]
```

- **Generations** record model name, input/output, token usage and latency as reported by
  the provider. Phase 6 already produces this metadata per call as `LLMCallRecord` (task,
  provider, model, prompt version, attempt, status, latency, `usage{input, output, total}`
  matching Langfuse's `usage_details`); Phase 8 only has to forward it. Cost is computed by Langfuse from its model price table, or from the usage we
  send. Nothing is fabricated: when a provider does not return usage, the field stays empty.
- **Retries** appear as separate generations with a `retry` attribute. **Errors** mark the span level as `ERROR`.
- The `fake` provider still produces real traces (model name `fake`) when Langfuse is enabled,
  so the tracing code path is testable without an API key.
- When `LANGFUSE_ENABLED=false`, the tracing wrapper is a **no-op**, and the app never
  depends on Langfuse being up.

### Self-hosting

Langfuse v3 self-hosting needs its own set of services: web and worker containers,
PostgreSQL, ClickHouse, Redis and S3-compatible blob storage. We run it as an **optional
Docker Compose profile** (`--profile observability`) that follows the official Langfuse
docker-compose, with image versions pinned from upstream in Phase 8. It is not bundled into
the core stack, because that would double the stack's resource use for a feature that is
optional in local development.

## 3. MLflow (Phase 7)

Implemented: see [ml-pipeline.md](ml-pipeline.md#7-mlflow-adr-011). The local tracking
server (Compose service `mlflow`, UI at `http://localhost:5000`) uses the `mlflow` database in
the local PostgreSQL as its backend store and the S3 emulator (`s3://$AWS_S3_BUCKET/mlflow/`,
proxied by the server) as its artifact store. Every training is one parent run (params, the
selected model's train/validation/test metrics, baseline metrics, lineage tags: owner, dataset,
version, workflow, model id, app and plan version) with one child run per candidate family,
the model artifact and `ml_plan.json` / `evaluation.json`.

**Why MLflow and Langfuse are separate:** MLflow answers "which model, trained on which data
with which parameters, performs how well?"; Langfuse (Phase 8) answers "what did the agent and
the LLM do, and what did it cost?". The workflow already carries the MLflow run id next to the
LLM call records, so a Phase 8 trace can link to the run.

## 4. Health endpoints (Phase 1)

| Endpoint | Meaning | Checks |
|---|---|---|
| `GET /health` | liveness: the process is up | none (always cheap) |
| `GET /ready` | readiness: can serve traffic | DB `SELECT 1` and S3 `HeadBucket`, reported separately; Redis added in Phase 9 |

`/ready` returns `503` in the standard error format with `details.checks`, and logs only the
exception type (driver messages can contain host or user names). When the database is down,
the probe can take up to `DB_CONNECT_TIMEOUT_SECONDS` plus DNS time; this was measured at
about 8 s locally with the default of 5 s. Probe timeouts are tuned in Phase 12.

Example log line (`LOG_FORMAT=json`):

```json
{"timestamp": "2026-09-24T14:46:05.371050+00:00", "level": "WARNING", "logger": "app.api.routes.health",
 "message": "readiness_check_failed", "request_id": "2005bdddb5204fa1a1e4c1073d84899e",
 "check": "database", "error_type": "OperationalError"}
```

Use `LOG_FORMAT=console` for human-readable local output.

## 5. AWS (Phase 12)

Container stdout goes to **CloudWatch Logs** through the Docker `awslogs` log driver, with a
log group per service and a retention policy. JSON logs are then queryable with CloudWatch
Logs Insights (for example, all lines for one `analysis_id`).
