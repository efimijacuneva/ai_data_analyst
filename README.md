# AI Data Analyst Platform

Upload a CSV or Excel dataset, ask a question in plain English, and get an answer that is
**computed from your data**. The answer is not invented by a language model.

> "Which product category generated the highest revenue?"
> → the question is planned by an LLM, **calculated by DuckDB**, charted in Python, and
> explained by an LLM that may only cite the computed numbers.

For predictive questions ("Predict customer churn"), the platform trains and evaluates
scikit-learn/XGBoost models, tracks them in MLflow, and reports the metrics. Every agent step
and LLM call is traced in Langfuse.

> **Project status:** Phases 1–8 are complete: backend foundation, authentication, dataset
> management (validated CSV/XLSX upload, S3 via SeaweedFS locally, immutable versions, Parquet,
> profiling), the **deterministic analytical engine** (AnalysisPlan DSL → compiler → sandboxed
> DuckDB), the **LangGraph agent workflow**, **LLM integration** (provider-agnostic routing,
> structured planning with bounded repair, grounded narrative) and the **ML engine**:
> classification and regression from a validated `MLPlan`, allowlisted scikit-learn pipelines
> trained in an isolated, time/memory-limited process, honest train/validation/test
> evaluation, MLflow tracking and pickle-free, owner-scoped models for inference, plus
> **Langfuse observability**: one privacy-safe trace per workflow (nodes, LLM generations,
> retries, errors), linked to the MLflow run, optional and never in the request's failure
> path. Background jobs (Phase 9) are next. See
> [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md).

## Architecture at a glance

```mermaid
flowchart LR
    UI[React UI] --> API[FastAPI]
    API --> PG[(PostgreSQL)]
    API --> S3[(S3)]
    API -- enqueue --> R[(Redis)] --> W[Celery worker]
    W --> G[LangGraph agents]
    G --> D[[DuckDB]]
    G --> ML[scikit-learn] --> MF[MLflow]
    G -. structured calls .-> LLM{{LLM provider}}
    G -. traces .-> LF[Langfuse]
    W --> PG & S3
```

The core design rule is that **the LLM plans and code computes.** The LLM returns a validated,
allowlisted analysis plan. Our code compiles it into parameterised SQL and runs it in a
sandboxed, read-only DuckDB. No LLM-generated SQL, Python or shell command is ever executed
([ADR-007](docs/decisions.md#adr-007-the-llm-emits-a-validated-plan-dsl-our-code-compiles-it-to-duckdb-sql)).

Full details: [docs/architecture.md](docs/architecture.md).

## Technology and why it is used

| Technology | Role |
|---|---|
| FastAPI, Pydantic | typed REST API with generated OpenAPI docs |
| PostgreSQL, SQLAlchemy, Alembic | application state and metadata, versioned migrations |
| S3 | datasets, charts, reports and model artifacts |
| Pandas, PyArrow, Parquet | ingestion, profiling, typed columnar storage |
| DuckDB | sandboxed analytical execution |
| LangGraph | explicit, testable multi-agent workflow |
| LLMProvider abstraction | provider-agnostic (Anthropic, OpenAI-compatible), with a deterministic fake for tests and key-less demos |
| scikit-learn, XGBoost, MLflow | ML training, evaluation, tracking, registry |
| Langfuse | LLM/agent traces: nodes, generations, tokens, latency, retries (metadata only) |
| Redis, Celery | background jobs with retries |
| Docker, Compose | reproducible local stack |
| AWS (S3, ECR, IAM, EC2, CloudWatch) | deployment |
| GitHub Actions, Terraform | CI/CD and infrastructure as code |

The reasoning behind each choice, and the rejected alternatives, are in
[docs/decisions.md](docs/decisions.md).

## Repository layout

```text
.
├── backend/                 # FastAPI app, agents, services, Celery worker (one Python package)
│   ├── app/
│   │   ├── api/             # routers + dependencies (HTTP only)
│   │   ├── agents/          # LangGraph orchestrator and agents
│   │   ├── core/            # config, logging, security, errors
│   │   ├── db/              # engine/session, ORM models, repositories
│   │   ├── schemas/         # Pydantic contracts
│   │   ├── services/        # storage, data, analysis, ml, reports
│   │   ├── llm/             # LLMProvider + implementations
│   │   ├── observability/   # tracing interface, redaction, Langfuse adapter
│   │   └── workers/         # Celery app and tasks
│   ├── migrations/          # Alembic migration environment + versions
│   ├── tests/               # unit / integration / api
│   ├── Dockerfile           # dev and runtime targets
│   └── pyproject.toml       # dependencies (uv.lock) + ruff/mypy/pytest config
├── frontend/                # React + TypeScript + Vite (Phase 10)
├── infrastructure/
│   ├── docker/              # supporting container config (Postgres init, nginx…)
│   ├── aws/                 # deployment scripts/config for EC2 (Phase 12)
│   └── terraform/           # infrastructure as code (Phase 14)
├── scripts/                 # dev.ps1 (Windows task runner), sample-data and smoke-test scripts
├── sample_data/             # demo datasets (generated by scripts/generate_sample_data.py) + example questions
├── docs/                    # architecture, ADRs, status
├── docker-compose.yml       # local stack
└── Makefile                 # developer commands (mirrored by scripts/dev.ps1)
```

## Getting started

**Prerequisites:** Docker Desktop, running. Everything else, including Python 3.12, uv,
Node and Terraform, runs in containers. Nothing needs to be installed globally.

**1. Configure the environment**

```bash
cp .env.example .env
```

Fill in at least `POSTGRES_PASSWORD` (letters and digits only, e.g. the output of
`python -c "import secrets; print(secrets.token_hex(24))"`), `JWT_SECRET` (≥ 32 characters) and
`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`. Locally these two are the credentials of the
**local S3 emulator** (SeaweedFS), so any random strings work; they are required so the
emulator never runs without authentication. If port 8000 is already used on your machine, set
`API_PORT` to a free port.

**2. Start the stack**

```bash
docker compose up -d --build     # postgres + s3 -> migrate + storage-init -> api
docker compose ps                # api and postgres should be "healthy"
```

**3. Check it works** (replace 8000 with your `API_PORT`)

| URL | Expected |
|---|---|
| http://localhost:8000/health | `{"status":"ok","version":"0.1.0"}` |
| http://localhost:8000/ready | `{"status":"ready","checks":{"database":"ok","storage":"ok"}}` |
| http://localhost:8000/docs | Swagger UI: register and log in under **auth**, then click **Authorize** |
| http://localhost:5000 | MLflow UI (runs, metrics, model artifacts of every training; `MLFLOW_PORT`) |

Authentication flow and curl examples: [docs/api.md](docs/api.md#3-authentication-phase-2).
Upload a demo dataset (after logging in): see [docs/api.md](docs/api.md#4-datasets-phase-3) and
the files in [sample_data/](sample_data/). Query it with an AnalysisPlan:
[docs/analytics-engine.md](docs/analytics-engine.md). An end-to-end check using only the
standard library: `python scripts/smoke_analysis_engine.py --base-url http://localhost:8000`.
The agent workflow (no LLM key needed; the default `LLM_PROVIDER=fake` is an offline demo model
that knows the registered example questions): `python scripts/smoke_agent_workflow.py --base-url http://localhost:8000`.

Machine learning (no key needed): `python scripts/smoke_ml_workflow.py --base-url http://localhost:8000`
trains a classifier and a regressor on `sample_data/churn.csv`, predicts with them, asks the
workflow "predict churn" and shows the rejections; the runs appear in the MLflow UI. Details:
[docs/ml-pipeline.md](docs/ml-pipeline.md).

**Using a real LLM (optional, costs provider credits).** Put the provider settings in your local
`.env` only (it is git-ignored; never commit a key), then restart the API:

```bash
# .env
LLM_PROVIDER=anthropic          # or openai_compatible (then also LLM_BASE_URL=https://.../v1)
LLM_MODEL=claude-opus-5         # any model id your provider offers
LLM_API_KEY=<your key>
```

`docker compose up -d --force-recreate api`, then run the opt-in check
`python scripts/smoke_llm_workflow.py --base-url http://localhost:8000` (prints the plan, the
computed result, the chart spec, the grounded narrative and token usage). Details:
[docs/agents.md](docs/agents.md).

**Tracing with Langfuse (optional, local).** Off by default; the platform works without it.
To run a self-hosted Langfuse next to the stack, put the Langfuse profile secrets and two
project keys of your choice into `.env` (the list and how to generate them are in
[.env.example](.env.example)), set `LANGFUSE_ENABLED=true`, then:

```bash
docker compose --profile observability up -d     # Langfuse web, worker, ClickHouse, Redis, MinIO, Postgres
docker compose up -d --force-recreate api        # the API picks up LANGFUSE_* from .env
```

Open http://localhost:3000 (`LANGFUSE_PORT`, bound to 127.0.0.1 only), log in with
`LANGFUSE_INIT_USER_EMAIL`/`LANGFUSE_INIT_USER_PASSWORD`, run a smoke script and open the
`ai-data-analyst.workflow` traces. Traces contain ids, codes, counts, timings and token usage
only; never questions, prompts, answers or data. Details:
[docs/observability.md](docs/observability.md#2-langfuse-phase-8).

**Common commands.** `make <target>` on Linux/macOS, or `.\scripts\dev.ps1 <target>` in
Windows PowerShell:

| Target | What it does |
|---|---|
| `up` / `down` / `logs` / `ps` | manage the stack (`down` keeps the database volume) |
| `test` | full test suite with coverage (unit + API + integration on a real `*_test` database) |
| `test-unit` | tests that need no database |
| `lint` / `format` / `typecheck` | ruff check + format check / auto-fix / mypy strict |
| `check` | lint + typecheck + test (what CI will run) |
| `migrate` | apply migrations |
| `revision` | new migration: `make revision m="add users"` or `.\scripts\dev.ps1 revision "add users"` |

The API container mounts `./backend` and reloads on change, so no rebuild is needed while
coding. Rebuild (`up --build`) only after dependency changes.

## Documentation

| Document | Contents |
|---|---|
| [architecture.md](docs/architecture.md) | system overview, layering, data model, CI/CD |
| [agents.md](docs/agents.md) | LangGraph topology, state, nodes, planner/tool boundaries, error semantics |
| [data-pipeline.md](docs/data-pipeline.md) | upload, validation, S3 layout, profiling |
| [analytics-engine.md](docs/analytics-engine.md) | AnalysisPlan DSL, compiler, DuckDB sandbox, null semantics, limits |
| [ml-pipeline.md](docs/ml-pipeline.md) | ML workflow, leakage prevention, MLflow |
| [observability.md](docs/observability.md) | logging, Langfuse, MLflow, health checks |
| [api.md](docs/api.md) | endpoints, error format, status codes |
| [security.md](docs/security.md) | threat model, controls, review log |
| [testing.md](docs/testing.md) | test strategy, evaluation framework |
| [aws.md](docs/aws.md) | deployment architecture (proposed) |
| [decisions.md](docs/decisions.md) | architecture decision records |
| [IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md) | phase tracker and acceptance checklist |

## Security

- Secrets come only from environment variables (a local `.env`, which is git-ignored) or AWS SSM.
  [.env.example](.env.example) contains placeholders only.
- Uploaded data, user questions and LLM output are all treated as untrusted. See
  [docs/security.md](docs/security.md).
