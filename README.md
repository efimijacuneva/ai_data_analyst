# AI Data Analyst Platform

[![CI](https://github.com/efimijacuneva/ai_data_analyst/actions/workflows/ci.yml/badge.svg)](https://github.com/efimijacuneva/ai_data_analyst/actions/workflows/ci.yml)

Upload a CSV or Excel dataset, ask a question in plain English, and get an answer that is
**computed from your data**. The answer is never invented by a language model.

> "Which product category generated the highest revenue?"
> → planned by an LLM as a validated plan, **calculated by DuckDB**, charted, and explained
> by an LLM that may only cite the computed numbers.

For predictive questions ("Predict customer churn") the platform trains and evaluates
scikit-learn models, tracks them in MLflow and reports honest test metrics. Questions run as
background jobs on Celery workers, so the API answers in milliseconds however long the work takes.

## Key capabilities

- **Web UI:** register and log in, upload datasets with progress, browse versions and profiles,
  ask a question, follow the job, cancel it, and read the result (grounded summary, key
  numbers, chart, table, plan and SQL) or download it as a Markdown report; job history, models
  and predictions.
- **Datasets:** validated CSV/XLSX upload (content sniffing, size, row, column and zip-bomb
  limits), immutable versions, a typed Parquet copy and an automatic profile.
- **Deterministic analytics:** a typed `AnalysisPlan` DSL compiled to parameterised SQL and
  executed in a sandboxed, read-only DuckDB with time, memory and result limits: filters,
  grouping, date buckets, top-N, and shares, differences, growth between periods and
  correlation, all computed by the engine.
- **Natural-language questions:** a LangGraph workflow routes the question, plans (with
  bounded repair), validates, executes, picks a chart and writes a grounding-checked narrative.
- **Machine learning:** classification and regression from a validated `MLPlan`, allowlisted
  pipelines trained in an isolated, time- and memory-limited process, train/validation/test
  evaluation against a baseline, pickle-free models, deterministic inference.
- **Background jobs:** durable job state in PostgreSQL, Redis + Celery execution, bounded
  retries, duplicate-delivery safety, cancellation and automatic recovery.
- **Observability:** structured JSON logs with redaction, MLflow experiment tracking, optional
  Langfuse traces of every workflow (metadata only), linked to the MLflow run.
- **Security:** JWT authentication, strict owner scoping of every resource, no LLM-generated
  SQL or code is ever executed, secrets only from the environment, a strict Content Security
  Policy for the UI.

## Architecture

```mermaid
flowchart LR
    browser([Browser]) --> ui[nginx<br/>React UI, /api proxy] --> api[FastAPI]
    client([API client]) --> api
    api --> pg[(PostgreSQL<br/>users, datasets, jobs, models)]
    api --> s3[(Object storage<br/>files, Parquet, job documents)]
    api -- "job id" --> redis[(Redis)] --> worker[Celery worker]
    worker --> wf[LangGraph workflow]
    wf --> duck[[DuckDB]]
    wf --> ml[scikit-learn] --> mlflow[(MLflow)]
    wf -. "structured calls" .-> llm{{LLM provider}}
    wf -. "traces (metadata)" .-> langfuse[(Langfuse, optional)]
    worker --> pg & s3
```

The core rule is **the LLM plans and code computes**. The LLM returns a validated, allowlisted
plan; our code compiles it and runs it in a sandbox. No LLM-generated SQL, Python or shell
command is ever executed
([ADR-007](docs/decisions.md#adr-007-the-llm-emits-a-validated-plan-dsl-our-code-compiles-it-to-duckdb-sql)).
Details: [docs/architecture.md](docs/architecture.md).

## Core components

| Component | Responsibility |
|---|---|
| React, TypeScript, Vite, nginx | the web UI, served with strict security headers; proxies `/api` on the same origin |
| FastAPI, Pydantic | HTTP API, authentication, validation, OpenAPI docs; submits jobs, never runs workflows |
| PostgreSQL, SQLAlchemy, Alembic | application state: users, datasets and versions, jobs, model references |
| S3 (SeaweedFS locally) | original files, Parquet copies, job questions and results, model artifacts (via MLflow) |
| DuckDB | isolated analytical execution, one in-memory database per query |
| LangGraph | the workflow: routing, planning, validation, execution, visualization, report |
| LLM provider | Anthropic or any OpenAI-compatible API behind one interface; an offline fake for tests and key-less demos |
| scikit-learn, skops | allowlisted model families, evaluation, pickle-free model files |
| MLflow | experiment tracking (parameters, metrics, lineage tags) and model artifacts |
| Redis + Celery | job queue and workers; execution only (state lives in PostgreSQL) |
| Langfuse | optional LLM/agent traces: nodes, generations, tokens, retries, errors |
| Docker Compose | the complete local stack |

## Data flow

1. **Upload:** the file is validated and parsed, stored with a Parquet copy and profiled; the
   version is immutable.
2. **Ask:** `POST /datasets/{id}/jobs` validates ownership and the version, stores the question
   in object storage and a `queued` job in PostgreSQL, queues the job id in Redis and returns `202`.
3. **Work:** a worker claims the job (exactly once), runs the workflow for the job's owner, and
   stores the outcome document; the job becomes `succeeded`, `failed` or `cancelled`.
4. **Read:** the client polls `GET /jobs/{id}` and reads `GET /jobs/{id}/result`: plan, computed
   result, chart spec, grounded report, and the metadata of every LLM call.

## AI / LLM architecture

- The model only produces closed, validated structures: a route decision, an `AnalysisPlan`,
  an `MLPlan` or a narrative. None of them can carry SQL, code, identities or paths.
- Untrusted content (the question, column names, sample values) is passed as delimited,
  escaped data blocks; system prompts are versioned; routing fails closed.
- Invalid plans are repaired a bounded number of times with the validator's feedback.
- The narrative is checked against the computed facts; if it cannot be grounded, a fact-only
  narrative is used instead.
- Details: [docs/agents.md](docs/agents.md).

## Analytical engine

Plans support filters, grouping (including date buckets), aggregations, ordering and top-N
limits. The compiler is the only SQL author: identifiers come from the schema, values are
bound parameters. DuckDB runs with external access and extensions disabled, a query timeout,
memory and thread limits, and result row/column caps. Details:
[docs/analytics-engine.md](docs/analytics-engine.md).

## ML capabilities

Classification and regression from an `MLPlan` (target, features, split, metric): data checks
with documented hard failures and warnings, preprocessing fitted on the training split only, a
seeded 70/15/15 split, a baseline, selection on validation, a single test evaluation, MLflow
tracking and SHA-256-verified, owner-scoped models for prediction. Training runs in a separate
process that is killed at the time limit and capped in memory. Details:
[docs/ml-pipeline.md](docs/ml-pipeline.md).

## Observability

- JSON logs with request, user, dataset and job context; secrets and content are redacted or
  never logged.
- MLflow answers "what happened to my model?"; Langfuse (optional, self-hosted profile) answers
  "what happened in my workflow?". They are linked through the workflow id.
- Correlation: `request_id → job_id → celery_task_id → workflow_id → Langfuse trace / MLflow run`.
- Details: [docs/observability.md](docs/observability.md).

## Asynchronous job execution

Jobs are durable rows with an explicit state machine (`queued → running → succeeded / failed /
cancelled`), enforced by conditional updates and a database trigger. Task messages carry only
the job id. Transient failures are retried a bounded number of times; permanent ones are not.
Duplicate deliveries are harmless (a job can be claimed once). Cancellation is immediate for
queued jobs and cooperative (between workflow steps) for running ones. Reconciliation publishes
jobs whose message was never sent and fails jobs whose worker died or that exceeded their
limits, so no job stays `queued` or `running` forever. Details: [docs/jobs.md](docs/jobs.md).

## Security model

- Everything a user owns (datasets, versions, jobs, results, models) is scoped by owner at the
  repository level; another user's resource is indistinguishable from a missing one (`404`).
- Uploaded data, questions and LLM output are untrusted; the model can only return validated
  structures, never executable code.
- Secrets come only from the environment (a local, git-ignored `.env`); `.env.example` holds
  placeholders. Only the worker calls the model, so Compose passes the LLM key (and the
  Langfuse keys) to the worker alone; the API never receives it.
- The UI keeps the token in memory and `sessionStorage` (never `localStorage`), renders charts
  from declarative specs only, never renders HTML from the backend, and is served with a strict
  Content Security Policy
  ([ADR-029](docs/decisions.md#adr-029-web-ui-same-origin-spa-backend-chart-specs-cooperative-job-ux)).
- Abuse protection: failed-login throttling, per-user request budgets and quotas, and a
  per-user daily limit on real language-model calls; private API responses are never
  cached ([docs/security.md](docs/security.md#6-rate-limits-and-quotas)).
- Local services publish ports on `127.0.0.1` only; Redis publishes none.
- Threat model, controls and review log: [docs/security.md](docs/security.md).

## Local development

**Prerequisite:** Docker Desktop, running. Python 3.12, uv and every service run in containers.

```text
backend/          FastAPI app, agents, services, Celery worker (one Python package)
  app/api/          routes + dependencies (HTTP only)
  app/agents/       LangGraph workflow, planners, prompts, grounding
  app/services/     storage, data, analysis engine, ML engine, jobs
  app/workers/      Celery configuration, tasks, job runner, worker process
  app/llm/          provider interface and implementations
  app/observability/  tracing interface, redaction, Langfuse adapter
  app/db/           models, repositories;  migrations/  Alembic
  tests/            unit / integration / api
frontend/         React + TypeScript web UI, nginx config, browser smoke test (see its README)
scripts/          smoke tests (standard library only), dev.ps1 task runner
sample_data/      demo datasets
docs/             architecture, ADRs, component documentation
infrastructure/   container configuration (Postgres init, MLflow image)
```

## Environment configuration

```bash
cp .env.example .env
```

Fill in at least `POSTGRES_PASSWORD` (letters and digits, e.g.
`python -c "import secrets; print(secrets.token_hex(24))"`), `JWT_SECRET` (≥ 32 characters) and
`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (credentials of the **local S3 emulator**: any
random strings; they are required so it never runs without authentication). Set `API_PORT` if
port 8000 is taken. Every other setting has a safe default and is documented in
[.env.example](.env.example).

**Real LLM (optional, costs provider credits):** set `LLM_PROVIDER` (`anthropic` or
`openai_compatible` + `LLM_BASE_URL`), `LLM_MODEL` and `LLM_API_KEY` in `.env`, then
`docker compose up -d --force-recreate api worker`. The default `LLM_PROVIDER=fake` is an offline
demo model that understands the registered example questions.

**Langfuse (optional):** set the profile secrets and project keys listed in `.env.example` and
`LANGFUSE_ENABLED=true`, then `docker compose --profile observability up -d` and recreate the
worker. UI: http://127.0.0.1:3000.

## Running the application

```bash
docker compose up -d --build     # postgres, s3, redis, mlflow -> migrate, storage-init -> api, worker, frontend
docker compose ps                # api, worker, frontend, redis, postgres, s3, mlflow: healthy
```

| URL (replace 8000 with `API_PORT`, 5173 with `FRONTEND_PORT`) | Expected |
|---|---|
| http://127.0.0.1:5173 | the web UI: create an account, upload `sample_data/sales.csv`, ask a question |
| http://127.0.0.1:8000/health | `{"status":"ok",...}` |
| http://127.0.0.1:8000/ready | database and storage `ok` |
| http://127.0.0.1:8000/docs | Swagger UI: register, log in, **Authorize** |
| http://127.0.0.1:5000 | MLflow UI |

End-to-end checks (standard library only, no LLM key needed):

```bash
python scripts/smoke_agent_workflow.py --base-url http://127.0.0.1:8000   # analysis jobs
python scripts/smoke_ml_workflow.py    --base-url http://127.0.0.1:8000   # ML engine + ml jobs
python scripts/smoke_jobs.py           --base-url http://127.0.0.1:8000   # queueing, cancellation
```

The API reloads on code changes; the worker does not (`docker compose restart worker`).

## Running tests

`make <target>` on Linux/macOS or `.\scripts\dev.ps1 <target>` in PowerShell:

| Target | What it does |
|---|---|
| `test` | full suite with branch coverage (unit, API and integration on a real `*_test` database and bucket) |
| `test-unit` | tests that need no database |
| `lint` / `format` / `typecheck` | ruff check + format check / auto-fix / mypy strict |
| `frontend-check` | frontend format check, lint, typecheck and unit tests (in Docker) |
| `eval` | evaluation of the analytics/LLM workflow: 43 cases, three scored layers, offline |
| `check` | lint + typecheck + test + frontend-check + eval |
| `migrate` / `revision` | apply migrations / create one |

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the same checks in the
same containers on every push and pull request: lint, types, the full suite on
PostgreSQL and the S3 emulator, the migration check, the evaluation, the frontend checks,
the image builds with a vulnerability gate, and the infrastructure checks
(`infrastructure/aws/validate.sh`: Terraform, Trivy, ShellCheck, compose, the host scripts'
tests, actionlint). It uses no secrets and deploys nothing. Deployment to the private
acceptance environment on AWS is the owner's, from the laptop with their own short-lived
`aws login` session (`scripts/aws/release.ps1`, `deploy.ps1`; the account's Free plan refuses
the OIDC provider a CI identity would need: ADR-037); it is implemented and validated locally
([docs/aws.md](docs/aws.md), [docs/runbook.md](docs/runbook.md)).

The suite is offline and deterministic: the LLM is a scripted fake, MLflow a temporary store or
fake, Celery is replaced by the real job runner executing inline, Langfuse exports into memory.
The evaluation runs questions through the real workflow and scores the answer, the plan
and the summary deterministically against independently computed ground truth
([docs/testing.md](docs/testing.md#5-llm--agent-evaluation-framework)).
A browser smoke test drives the real UI against the running stack
([frontend/README.md](frontend/README.md)). See [docs/testing.md](docs/testing.md).

## Real-model evaluation

The same evaluation also runs against the configured real provider, paced to a free tier's
per-minute and daily token limits and resumable across days (the key stays in the worker):

```bash
docker compose run --rm --no-deps worker python -m evals --mode configured --run-dir eval-runs/<name>
docker compose run --rm --no-deps worker python -m evals.compare eval-runs/<name>   # vs the offline baseline
```

Against `openai/gpt-oss-120b` on Groq's free tier, the final run passed **27 of the 29** cases a
real model can run (93%; the first run passed 69% of the cases it could score), with no request
refused and about 6,500 tokens per question. Each run found something real users would also have
met (answers the provider rejected as invalid JSON, `null` written for empty lists, the answer
schema sent twice) and each was fixed and measured again. Runs, findings and numbers:
[docs/testing.md](docs/testing.md#real-model-results-groq-gpt-oss-120b-free-tier).

## API overview

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/auth/register`, `/api/v1/auth/login`; GET `/api/v1/auth/me` | accounts and tokens |
| POST | `/api/v1/datasets/upload`; GET/DELETE `/api/v1/datasets/...` | datasets and versions |
| POST | `/api/v1/datasets/{id}/jobs` | ask a question (`job_type`: `analysis` or `ml`) → `202` |
| GET | `/api/v1/jobs`, `/api/v1/jobs/{id}`, `/api/v1/jobs/{id}/result` | follow jobs, read results |
| POST | `/api/v1/jobs/{id}/cancel` | cancel a job |
| POST | `/api/v1/datasets/{id}/query` | run an AnalysisPlan directly (engine) |
| POST | `/api/v1/datasets/{id}/models`; GET `/api/v1/models...`; POST `/api/v1/models/{id}/predictions` | train from an MLPlan, inspect models, predict |

Errors always have the shape `{"error": {"code", "message", "request_id", "details"}}`. Full
reference: [docs/api.md](docs/api.md) and the live OpenAPI spec at `/docs`.

## Limitations

- With the offline fake provider only the registered example questions are understood; open
  questions need a real LLM provider.
- The grounding check is lexical (English); it can fall back to a fact-only narrative.
- Cancellation of a running job is cooperative: the step in progress (an LLM call, a query, a
  training run, each bounded) finishes first.
- Training from an explicit `MLPlan` (`POST /datasets/{id}/models`) is still synchronous (it is
  bounded by the training time limit); questions that train models run as jobs.
- The UI keeps the session token in `sessionStorage` (readable by scripts in the tab, mitigated
  by the CSP) and has no token refresh; the job list does not include the question text.
- Local services have no authentication beyond network isolation (MLflow, Redis) and are bound
  to localhost / the Compose network.
- Rate limits use fixed windows; while Redis is down they count in each API process (weaker
  than the shared counts); the LLM limit counts calls,
  not tokens. Behind a reverse proxy, `API_TRUSTED_PROXIES` must be set.
- With a real model (Groq `gpt-oss-120b`), a comparison of named groups can include the missing
  group as an extra row, and a summary that explains an uncomputable value with "because" is
  replaced by the fact-only summary. On Groq's free tier a question uses about 6,500 tokens, so
  about 20 questions fit in a day.

## Future technical improvements

- httpOnly cookie sessions with CSRF protection for the UI.
- Authentication and TLS for Redis and MLflow outside local development.
- A public deployment (TLS, DNS) after the private 4 GiB acceptance run; managed PostgreSQL
  and Redis if one server stops being enough ([docs/aws.md](docs/aws.md)).
- Moving explicit-plan training to the job queue; per-queue worker scaling.
- Running the real-model evaluation automatically on every prompt change (today it is started
  by hand), and publishing its layers as Langfuse scores.

## Documentation

| Document | Contents |
|---|---|
| [architecture.md](docs/architecture.md) | system overview, layering, data model |
| [frontend/README.md](frontend/README.md) | the web UI: features, backend integration, security, commands |
| [jobs.md](docs/jobs.md) | background jobs: lifecycle, retries, idempotency, cancellation, recovery |
| [database.md](docs/database.md) | PostgreSQL: roles and privileges, connections, memory, durability, backups |
| [agents.md](docs/agents.md) | LangGraph workflow, LLM layer, prompts, grounding |
| [data-pipeline.md](docs/data-pipeline.md) | upload, validation, storage layout, profiling |
| [analytics-engine.md](docs/analytics-engine.md) | AnalysisPlan DSL, compiler, DuckDB sandbox |
| [ml-pipeline.md](docs/ml-pipeline.md) | ML workflow, leakage prevention, MLflow |
| [observability.md](docs/observability.md) | logging, correlation, Langfuse, MLflow, health checks |
| [api.md](docs/api.md) | endpoints, error format, status codes |
| [security.md](docs/security.md) | threat model, controls, review log |
| [testing.md](docs/testing.md) | test strategy and suites |
| [aws.md](docs/aws.md) | the private AWS acceptance environment: network, IAM, secrets, memory, deployments, backups, cost |
| [runbook.md](docs/runbook.md) | the owner's procedure: gates G1 and G2, pre-flight, acceptance run, operation, teardown |
| [decisions.md](docs/decisions.md) | architecture decision records |
| [IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md) | implementation status and acceptance checklist |

## License

Copyright (c) 2026 Efimija Cuneva. All rights reserved. The code is public so that the work
can be seen; it may not be used, copied or distributed without permission. See
[LICENSE](LICENSE).
