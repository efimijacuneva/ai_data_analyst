# Observability

> **Status:** Design (Phase 0). Structured logging is implemented in Phase 1, MLflow in
> Phase 7, Langfuse in Phase 8, CloudWatch in Phase 12.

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
  the provider. Cost is computed by Langfuse from its model price table, or from the usage we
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

See [ml-pipeline.md](ml-pipeline.md#4-mlflow-integration). The tracking server uses
PostgreSQL (a separate database in the same local Postgres instance) as its backend store and
S3 as its artifact store.

## 4. Health endpoints (Phase 1)

| Endpoint | Meaning | Checks |
|---|---|---|
| `GET /health` | liveness: the process is up | none (always cheap) |
| `GET /ready` | readiness: can serve traffic | DB `SELECT 1`; Redis/S3 added as those phases land |

## 5. AWS (Phase 12)

Container stdout goes to **CloudWatch Logs** through the Docker `awslogs` log driver, with a
log group per service and a retention policy. JSON logs are then queryable with CloudWatch
Logs Insights (for example, all lines for one `analysis_id`).
