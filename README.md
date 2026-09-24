# AI Data Analyst Platform

Upload a CSV or Excel dataset, ask a question in plain English, and get an answer that is
**computed from your data**. The answer is not invented by a language model.

> "Which product category generated the highest revenue?"
> → the question is planned by an LLM, **calculated by DuckDB**, charted in Python, and
> explained by an LLM that may only cite the computed numbers.

For predictive questions ("Predict customer churn"), the platform trains and evaluates
scikit-learn/XGBoost models, tracks them in MLflow, and reports the metrics. Every agent step
and LLM call is traced in Langfuse.

> **Project status:** Phase 0 (architecture and initialization) is complete. There is no
> runnable application yet. See [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md).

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
│   └── tests/               # unit / integration / api
├── frontend/                # React + TypeScript + Vite (Phase 10)
├── infrastructure/
│   ├── docker/              # supporting container config (Postgres init, nginx…)
│   ├── aws/                 # deployment scripts/config for EC2 (Phase 12)
│   └── terraform/           # infrastructure as code (Phase 14)
├── scripts/                 # dev, sample-data and smoke-test scripts
├── sample_data/             # demo datasets + example questions
└── docs/                    # architecture, ADRs, status
```

## Getting started

> Available from Phase 1. This section will contain the exact, tested commands.

**Prerequisites:** Docker Desktop, running. Everything else, including Python 3.12, Node and
Terraform, runs in containers. Nothing needs to be installed globally.

```bash
cp .env.example .env     # then fill in local values, e.g. JWT_SECRET
# Phase 1+: docker compose up --build
```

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
