# AI Data Analyst Platform

Upload a CSV or Excel dataset, ask a question in plain English, and get an answer that is
**computed from your data**. The answer is not invented by a language model.

> "Which product category generated the highest revenue?"
> → the question is planned by an LLM, **calculated by DuckDB**, charted in Python, and
> explained by an LLM that may only cite the computed numbers.

For predictive questions ("Predict customer churn"), the platform trains and evaluates
scikit-learn/XGBoost models, tracks them in MLflow, and reports the metrics. Every agent step
and LLM call is traced in Langfuse.

> **Project status:** Phases 1–2 are complete: backend foundation (config, structured
> logging, PostgreSQL + Alembic, health checks, Docker) and authentication (register, login,
> JWT, Argon2id). Features arrive phase by phase. See [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md).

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
| LLMProvider abstraction | provider-agnostic, with a deterministic fake for tests |
| scikit-learn, XGBoost, MLflow | ML training, evaluation, tracking, registry |
| Langfuse | LLM/agent traces, tokens, cost, evaluations |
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
│   │   ├── observability/   # Langfuse tracing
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
├── sample_data/             # demo datasets + example questions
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
`python -c "import secrets; print(secrets.token_hex(24))"`). If port 8000 is already used
on your machine, set `API_PORT` to a free port.

**2. Start the stack**

```bash
docker compose up -d --build     # postgres -> migrate (alembic upgrade head) -> api
docker compose ps                # api and postgres should be "healthy"
```

**3. Check it works** (replace 8000 with your `API_PORT`)

| URL | Expected |
|---|---|
| http://localhost:8000/health | `{"status":"ok","version":"0.1.0"}` |
| http://localhost:8000/ready | `{"status":"ready","checks":{"database":"ok"}}` |
| http://localhost:8000/docs | Swagger UI: register and log in under **auth**, then click **Authorize** |

Authentication flow and curl examples: [docs/api.md](docs/api.md#3-authentication-phase-2).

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
| [agents.md](docs/agents.md) | agent graph, analysis workflow, prompt-injection posture |
| [data-pipeline.md](docs/data-pipeline.md) | upload, validation, S3 layout, profiling, safe execution |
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
