# Observability

> **Status:** structured logging (API and worker), request and job correlation, health
> endpoints, MLflow experiment tracking and Langfuse LLM/agent tracing are implemented.
> CloudWatch belongs to the (not yet built) cloud deployment.

Three signals, each answering a different question:

| Signal | Tool | Question it answers |
|---|---|---|
| Structured logs | Python logging, JSON output, CloudWatch in AWS | What happened in this request or job, and why did it fail? |
| LLM/agent traces | Langfuse | What did the agent decide, which LLM calls and tools ran, how long did they take, and how many tokens and how much money did they cost? |
| ML experiments | MLflow | Which model was trained on which data, with which params, and how well did it perform? |

## 1. Structured logging

- JSON lines to stdout. Docker and CloudWatch collect stdout, so the app never manages log files.
- Context propagated with `contextvars` and attached to every log line:
  `request_id`, `user_id`, `dataset_id`, `job_id`, `step`, `duration_ms`.
- `request_id` comes from an inbound `X-Request-ID` header (validated) or is generated and is
  returned in the response header. A job stores the `request_id` of its submission; every
  worker log line of a job carries `job_id` (and `user_id`, `dataset_id`).
- The API and the worker use the same configuration (JSON, redaction, `LOG_LEVEL`); the
  worker takes logging over from Celery, whose own `celery`/`kombu`/`amqp` loggers are pinned
  to WARNING (their INFO records carry task arguments and broker details).
- **Redaction:** a logging filter drops or masks keys such as `password`, `token`,
  `authorization`, `secret`, `api_key` and `aws_secret_access_key`. Request bodies and dataset
  contents are never logged.
- `user_id` is added to the access-log line of every authenticated request. It is set by the
  auth dependency through `request.state`. Auth events (`user_registered`, `login_failed` with a
  `reason`, `login_succeeded`, `token_rejected`) identify users by id only, never by email.
- Dataset events (`dataset_version_created`, `dataset_deleted`, `profiling_failed`,
  `storage_error`, `orphaned_objects`, `request_body_too_large`) carry ids, shape and sizes,
  **never cell values or file names**. Parser and profiler failures are logged by exception type only.
- `analysis_executed` logs dataset/version ids, mode, operation count, columns
  loaded, rows returned, truncation and duration: **never the plan's values, the SQL or
  result data**. DuckDB errors are logged by exception type only.
- Agent workflow: `workflow_node_completed` (workflow id, dataset id, node, status,
  duration), `workflow_node_failed` (exception type only) and `workflow_completed` (status,
  planner, attempts, node count, error code, duration). **Never the question text**, plan values
  or results. Each workflow outcome also carries `steps` with per-node timings; a run stopped
  between nodes logs `workflow_interrupted` (node and code: `JOB_CANCELLED`, `JOB_TIMED_OUT`).
- Background jobs: `job_submitted`, `job_enqueued` / `job_enqueue_failed` /
  `job_queue_publish_failed` (exception type only), `job_started`, `job_finished` (status,
  error code, duration), `job_retry_scheduled` (error code, retry count, countdown),
  `job_skipped` (reason: duplicate delivery, not found, type mismatch), `job_claim_failed`,
  `job_state_write_failed`, `job_result_discarded`, `job_cancelled`,
  `job_cancellation_requested`, reconciliation (`jobs_reconciled`, `job_timed_out`,
  `job_queue_timeout`, `job_worker_lost`) and `worker_ready` / `worker_shutdown`. All carry ids,
  codes, counts and durations only; never the question, a broker URL or a credential.
- LLM calls: `llm_call_completed` per call (success or failure) with task
  (`route`/`plan`/`report`), provider, model, prompt version, attempt, status, error code,
  latency and `usage {input, output, total}` tokens as reported by the provider (`null` when it
  reports none). `llm_request_rejected` adds, for a request an OpenAI-compatible service
  refused, its HTTP status and short error code (e.g. `413 request_too_large`; never the
  service's message). `workflow_completed` adds the intent, the number of LLM calls and
  `llm_usage_total`. The same `LLMCallRecord`s are part of the job's stored outcome
  (`llm_calls`) and of its failure details.
  **Intentionally not logged:** prompts, completions, the question, plan or result values, API
  keys and authorization headers. The `anthropic`, `openai`, `httpx`, `httpx2`, `httpcore` and
  `httpcore2` loggers (and `langfuse` and `opentelemetry`) are pinned to
  WARNING whatever `LOG_LEVEL` is, so SDK debug output (which includes request details and
  span payloads) never reaches the logs.
- ML: `ml_training_completed` (model id, dataset/version ids, task, selected
  family, candidate/row/feature/warning counts, MLflow run id, duration),
  `ml_prediction_completed` (model id, row count), `ml_training_timeout`,
  `ml_training_process_died`, `ml_training_failed` (exception type only),
  `mlflow_logging_failed` / `mlflow_download_failed` (exception type only). **Never logged:**
  feature values, predictions, target values or MLflow error text.
- Tracing: `observability_error` (backend, operation, exception type only) when the tracing
  backend fails, `observability_disabled` (reason) at worker start when Langfuse is enabled but
  incomplete, `llm_call_listener_failed` (exception type only). `application_startup` (API)
  logs the ML tracking and job queue mode.
- Database errors: SQLAlchemy runs with `hide_parameters=True`, and PostgreSQL `DETAIL:` lines
  (which contain row values) are replaced with `[REDACTED]` in every formatted traceback.
- Errors: full stack traces go to the logs (internal). Clients get only
  `{error: {code, message}}` and the `request_id` (see [api.md](api.md)).

### Correlation

```text
request_id ─ job_id ─┬─ celery_task_id
                     └─ workflow_id ─┬─ Langfuse trace (id derived from it; metadata has job_id)
                                     └─ MLflow run (tag ada.workflow_id); job has mlflow_run_id
```

Given any one of them: the job (`GET /jobs/{id}`) shows `workflow_id`, `model_id` and
`mlflow_run_id`; worker logs are filtered by `job_id`; the Langfuse trace is found from the
`workflow_id`. Retries of a job reuse its workflow id, so one job is one logical trace.

## 2. Langfuse

Langfuse answers **"what happened during my LLM/agent workflow?"**: which route the request
took, which nodes ran and how long each took, which LLM calls were made (task, model, prompt
version, attempt, tokens, latency, errors), whether a plan had to be repaired or a narrative
regenerated, how the workflow ended, and which MLflow run it produced.

### Architecture

```mermaid
flowchart LR
    user([User]) --> api[FastAPI]
    api -- "job id" --> worker["Celery worker<br/>JobRunner"]
    worker --> wf["AnalysisWorkflow.run<br/>(one trace per workflow_id)"]
    wf --> nodes[LangGraph nodes]
    nodes -->|"node start/end<br/>(guarded helpers)"| trace
    nodes --> llm["LLM calls<br/>(LLMCallRecorder)"]
    llm -->|"LLMCallListener<br/>start/finish"| trace
    nodes --> analysis[AnalysisEngine / DuckDB]
    nodes --> ml["MLService<br/>(train)"]
    ml --> mlflow[("MLflow<br/>run, params, metrics, model")]
    subgraph obs["app/observability (never in the correctness path)"]
        trace["WorkflowTrace protocol<br/>(no-op by default)"] --> lf["LangfuseTracer<br/>safe_metadata + mask"]
    end
    lf -. "OTLP, background thread" .-> langfuse[("Langfuse<br/>traces")]
    langfuse -. "mlflow_run_id" .-> mlflow
    mlflow -. "ada.workflow_id" .-> langfuse
```

* **Provider-neutral interface** (`app/observability/base.py`): `Tracer` →
  `WorkflowTrace` (`start_node`, `end_node`, `event`, `llm_call_started`,
  `llm_call_finished`, `finish`). The workflow depends on it; `NoopTracer` is the default.
  `LangfuseTracer` (`langfuse_tracer.py`) is the only module that imports the Langfuse SDK
  (architecture test).
* **Three existing hooks, no business-logic changes:** `AnalysisWorkflow.run` starts and
  finishes the trace; the graph's node wrapper reports node start/end through guarded helpers
  (`app/agents/observation.py`); `LLMCallRecorder` notifies an `LLMCallListener`
  when a call starts and finishes, so the generation observation reuses the existing
  `LLMCallRecord` (no second usage model). LangChain/LangGraph callback handlers are **not**
  used: they capture node inputs and outputs (the question, rows, prompts).
* **SDK:** `langfuse` 4.15.6 (the v4, OpenTelemetry-based SDK), with its own `TracerProvider`
  (the global one is untouched), `should_export_span=is_langfuse_span` (only our spans; no
  GenAI auto-instrumentation spans, which may carry prompts), the redaction `mask`, and the
  OTel resource `service.name=ai-data-analyst-api`. Server: Langfuse **4.46.0** (v4
  "events-only" mode: data is read through `/api/public/v2/observations`).

### Trace model

One trace per workflow run. The trace id is **derived from the `workflow_id`**
(`Langfuse.create_trace_id(seed=workflow_id)`), so a workflow id from an API response or a log
line finds its trace; repairs and regenerations never create extra traces.

| Observation | Type | Metadata (all allowlisted, see Privacy) |
|---|---|---|
| `workflow` (root) | agent | workflow, dataset, requested version, request ids; at the end: status, route, intent, planner, planning attempts, node/LLM-call counts, total tokens, failed node, error code/category, dataset version, **model id, MLflow run/experiment id**, narrative source, grounding result, duration |
| `orchestrator` (the router) | span | intent, route |
| `dataset_context` | span | version id/number, row and column counts, profile available |
| `analysis_planner`, `ml_planner` | span | attempt, `retry_kind` (`initial`/`planner_repair`), outcome (`plan`/`repair_requested`/`failed`), planner |
| `analysis_validator`, `ml_validator` | guardrail | attempt, valid, issue count, issue codes |
| `analysis_executor` | tool | row count, truncated, mode |
| `ml_trainer` | tool | **model id, MLflow run id, experiment id**, task type, selected family, candidate count, rows used, warning count |
| `visualization_planner` | span | chart type, chart count |
| `report_preparation` | span | report kind, key metric count |
| `report_narrative` + event `grounding` | span + event | narrative source, grounding (`passed`/`fallback`/`not_applicable`), LLM attempts, rejected issue count and kinds |
| `llm.<task>` (route, plan, ml_plan, report) | generation | model, provider, prompt version, attempt, `retry_kind`, status, error code/category, latency; `usage_details {input, output, total}` |
| `complete` / `handle_failure` | span | status |
| event `workflow.result` | event | carries the final trace-level metadata (status, route, MLflow run id, ...) |

Trace-level attributes: `user_id` (internal UUID), trace name `ai-data-analyst.workflow`,
tags `ai-data-analyst`, `status:<status>`, `route:<route>`, environment (`APP_ENV`), release
(app version). Every node has start/end times and `status`; failed nodes and calls have level
`ERROR`, `status_message` = the error code, and an `error_category`.

**Retries and repairs are metadata, not new traces:** a planner repair is a second planner
node and a second `llm.plan` generation with `attempt=2, retry_kind=planner_repair`; a
grounding regeneration is a second `llm.report` with `retry_kind=grounding_regeneration`, and
the `grounding` event says `passed` or `fallback`. Transport retries inside the provider SDKs
(connection errors, 429/5xx) are not visible to the application; they are part of one
generation's latency (see agents.md §5).

**Error categories** (`app/observability/errors.py`) are derived from the existing safe error
codes: `timeout`, `authentication_error`, `rate_limited`, `provider_error`, `malformed_output`
(`LLM_MALFORMED_OUTPUT`, `LLM_OUTPUT_TOO_LONG`, `LLM_SCHEMA_MISMATCH`),
`validation_error`, `planning_failed`, `grounding_failed`, `execution_failed`,
`ml_training_failed`, `artifact_error`, `tracking_error`, `not_found`, `internal_error`, ...
No exception text or message is ever used.

**Cost:** we send token usage only (`usage_details`); we never send `cost_details` and hold no
price table. Langfuse computes a cost only where its own model price table knows the model
(e.g. current Anthropic/OpenAI model names); the offline `fake-model` has no cost.

### MLflow ↔ Langfuse

| | MLflow | Langfuse |
|---|---|---|
| Question it answers | "What happened to my ML experiment/model?" | "What happened during my LLM/agent workflow?" |
| Unit | run (params, metrics, model artifact) | trace (nodes, LLM generations, events) |
| Link | tag `ada.workflow_id` (→ the trace id is derived from it) | metadata `mlflow_run_id`, `mlflow_experiment_id`, `model_id` on the trace and the `ml_trainer` observation |

Debugging path: question → Langfuse trace (by workflow id) → `ml_planner` (attempts, repair)
→ `ml_trainer` (`mlflow_run_id`) → MLflow run → metrics and model artifact. Verified live: the
run id on a trace resolves to a FINISHED MLflow run whose `ada.workflow_id` tag is that trace's
workflow id. Works for classification and regression (tested).

### Privacy and redaction

Default and only behaviour: **metadata only**. There is deliberately no switch to record
content: the tracing layer never receives the question, prompts, completions, plan values,
dataset rows, predictions, feature values or credentials.

1. **Interfaces carry no content:** `WorkflowTraceStart` and `LLMCallStart` have only
   identifiers and versions (architecture test over their fields).
2. **Allowlist** (`redaction.safe_metadata`): only listed keys (ids, codes, counts, timings,
   versions); values must be scalars; strings ≤ 200 characters of `[A-Za-z0-9 _.:,/@+=-]`, so a
   prompt, JSON, traceback, header or row cannot fit. Everything else is dropped.
3. **Never input/output:** the adapter never sets observation input or output (architecture
   test); the SDK `mask` replaces anything that would be exported there and re-filters metadata.
4. **Only our spans, only our provider:** own `TracerProvider`, `should_export_span`.
5. **User identity:** the internal user UUID, never an email.

Tests assert on the exact OTLP payload (in-memory exporter) that the question, system and user
prompts, completions (plan JSON, narrative), dataset values, test metrics/feature names of ML
runs, the Langfuse secret key and authorization headers are absent; the live check against a
local Langfuse found none of them in the stored observations either.

### Failure behaviour: never in the correctness path

* Exports run in the SDK's background batch processor (bounded by `LANGFUSE_TIMEOUT_SECONDS`);
  no request waits for Langfuse. The only blocking call is `shutdown()` at application exit.
* Every trace method is guarded: the first SDK failure is logged as `observability_error`
  (exception type only) and that trace stops recording; the workflow continues. The agent-side
  helpers are guarded too, so a bug in metadata extraction cannot fail a node.
  `LLMCallRecorder` isolates its listener; the app's shutdown hook isolates the tracer.
* Misconfiguration never prevents startup: disabled, incomplete or unbuildable configuration
  yields the no-op tracer (with `observability_disabled` for the last two).
* Tested with SDK exceptions at every stage, a failing tracer/trace/listener, and a local
  HTTP server playing Langfuse: unreachable, 401, 500, garbage response, hanging (workflow
  unaffected, never slower; shutdown bounded by the timeout, ~1.5 s with a hanging server).

### Configuration

| Setting | Default | Meaning |
|---|---|---|
| `LANGFUSE_ENABLED` | `false` | tracing on/off; the app runs without Langfuse credentials |
| `LANGFUSE_BASE_URL` | Compose: `http://langfuse-web:3000` | where traces go |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | empty | project keys (secret is a `SecretStr`; only in `.env`) |
| `LANGFUSE_SAMPLE_RATE` | `1.0` | fraction of workflows traced |
| `LANGFUSE_TIMEOUT_SECONDS` | `5` | per export request |

### Self-hosting (local only)

`docker compose --profile observability up -d` starts Langfuse v4 as upstream defines it:
`langfuse-web` and `langfuse-worker` (4.46.0), ClickHouse 25.12, Redis 7.4, MinIO (pinned by
digest), and its **own** PostgreSQL: none of it shared with the application's database,
bucket or (future) Redis. Differences from the official compose file: every secret comes from
`.env` (no `CHANGEME` defaults; `langfuse-config-check` refuses to start the stack until all
are set, while the default stack is unaffected), Langfuse's own telemetry is off
(`TELEMETRY_ENABLED=false`), only the web UI is published and only on `127.0.0.1`
(`LANGFUSE_PORT`, 3000), and the first start creates the organisation, the project with the
app's keys, and one UI user (`LANGFUSE_INIT_*`). Nothing here is deployed.

## 3. MLflow

Implemented: see [ml-pipeline.md](ml-pipeline.md#7-mlflow-adr-011). The local tracking
server (Compose service `mlflow`, UI at `http://localhost:5000`) uses the `mlflow` database in
the local PostgreSQL as its backend store and the S3 emulator (`s3://$AWS_S3_BUCKET/mlflow/`,
proxied by the server) as its artifact store. Every training is one parent run (params, the
selected model's train/validation/test metrics, baseline metrics, lineage tags: owner, dataset,
version, workflow, model id, app and plan version) with one child run per candidate family,
the model artifact and `ml_plan.json` / `evaluation.json`.

**Why MLflow and Langfuse are separate:** MLflow answers "which model, trained on which data
with which parameters, performs how well?"; Langfuse answers "what did the agent and the LLM
do, and what did it cost?". They are linked both ways (section 2, MLflow ↔ Langfuse).

## 4. Health endpoints

| Endpoint | Meaning | Checks |
|---|---|---|
| `GET /health` | liveness: the process is up | none (always cheap) |
| `GET /ready` | readiness: can serve traffic | DB `SELECT 1` and S3 `HeadBucket`, reported separately. Redis is deliberately not a readiness dependency: submissions are durable and published later if the broker is down |
| worker (Compose healthcheck) | the worker answers a Celery control ping through the broker | `celery inspect ping` for this node |

`/ready` returns `503` in the standard error format with `details.checks`, and logs only the
exception type (driver messages can contain host or user names). When the database is down,
the probe can take up to `DB_CONNECT_TIMEOUT_SECONDS` plus DNS time; this was measured at
about 8 s locally with the default of 5 s.

Example log line (`LOG_FORMAT=json`):

```json
{"timestamp": "2026-09-24T14:46:05.371050+00:00", "level": "WARNING", "logger": "app.api.routes.health",
 "message": "readiness_check_failed", "request_id": "2005bdddb5204fa1a1e4c1073d84899e",
 "check": "database", "error_type": "OperationalError"}
```

Use `LOG_FORMAT=console` for human-readable local output.

## 5. AWS (planned)

Container stdout goes to **CloudWatch Logs** through the Docker `awslogs` log driver, with a
log group per service and a retention policy. JSON logs are then queryable with CloudWatch
Logs Insights (for example, all lines for one `analysis_id`).
