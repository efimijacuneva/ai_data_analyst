# Architecture

> **Status:** Design document written in Phase 0. Sections are marked with the phase
> in which they are implemented. See [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)
> for what actually exists today.

## 1. Goals and non-goals

**Goals**

- Answer natural-language questions about user-uploaded tabular data with answers that are
  **computed**, not generated. The LLM plans and explains; deterministic code calculates.
- Train and evaluate ML models when a question calls for prediction, with every run tracked.
- Be observable end to end: structured logs, agent/LLM traces, ML experiment tracking.
- Be secure by default: uploaded data and LLM output are treated as untrusted input.
- Be reproducible: one `docker compose` command locally, Terraform + CI/CD for AWS.

**Non-goals**

- A general "chat with anything" assistant. The system only answers questions about datasets.
- Executing arbitrary SQL or Python produced by an LLM. This is never done (see ADR-007).
- Multi-tenant enterprise features such as organisations, SSO or billing.
- Real-time streaming analytics or datasets larger than a single worker's memory.

## 2. System overview

```mermaid
flowchart TB
    user([User / Browser])

    subgraph client["Frontend (React + Vite, served by nginx)"]
        ui[Web UI]
    end

    subgraph api_layer["API (FastAPI)"]
        auth[Auth: JWT + ownership checks]
        routes[REST routes /api/v1]
        svc[Services: datasets, analyses, models, reports]
    end

    subgraph async_layer["Background processing"]
        redis[(Redis<br/>Celery broker)]
        worker[Celery worker]
        subgraph agent_graph["LangGraph agent workflow"]
            orch[Orchestrator]
            prof[Profiling agent]
            ana[Analysis agent]
            ml[ML agent]
            viz[Visualization agent]
            rep[Report agent]
        end
    end

    subgraph data_layer["State and storage"]
        pg[(PostgreSQL<br/>metadata and state)]
        s3[(S3<br/>datasets, artifacts, models, reports)]
        duck[[DuckDB<br/>in-process, read-only, per query]]
    end

    subgraph obs["Observability"]
        mlflow[MLflow<br/>runs, metrics, model artifacts]
        langfuse[Langfuse<br/>traces, generations, tokens]
        logs[Structured JSON logs<br/>CloudWatch in AWS]
    end

    llm{{LLM provider<br/>behind the LLMProvider interface}}

    user --> ui --> routes
    routes --> auth --> svc
    svc --> pg
    svc --> s3
    svc -- enqueue --> redis --> worker
    worker --> orch
    orch --> prof & ana & ml
    prof & ana & ml --> viz --> rep
    ana --> duck
    duck -. reads Parquet copy .-> s3
    ml --> mlflow
    orch & ana & ml & rep -. structured calls .-> llm
    worker --> pg
    worker --> s3
    agent_graph -. "traces (metadata only)" .-> langfuse
    langfuse -. mlflow_run_id .-> mlflow
    api_layer & async_layer -. logs .-> logs
```

### Request lifecycle, in short

1. The **API** authenticates the user, validates input, writes metadata to **PostgreSQL**,
   stores files in **S3**, and for long work **enqueues** a Celery task and returns `202`.
2. The **worker** runs the **LangGraph** workflow. The LLM turns the question into a
   *structured plan* (validated Pydantic objects). Deterministic code runs the plan on
   **DuckDB** (analytics) or **scikit-learn** (ML) and renders charts. The LLM may then
   explain the computed facts; that text is grounding-checked and replaced by a fact-only
   summary if it cannot be verified (Phase 6, [agents.md](agents.md)).
3. Results, steps and artifacts are persisted (PostgreSQL rows + S3 objects). The client
   polls `/status` and then reads `/result`.
4. Each workflow is one **Langfuse** trace (its id derived from the workflow id): every
   node, LLM call (generation), retry/repair and the outcome, as metadata only, exported in
   the background so tracing can never fail or slow a request (Phase 8). Each ML run is
   logged in **MLflow**; the trace carries the MLflow run id and the run carries the
   workflow id ([observability.md](observability.md)).

## 3. Component responsibilities

| Component | Responsibility | Why it exists | Phase |
|---|---|---|---|
| FastAPI app | HTTP API, auth, validation, OpenAPI | Typed request/response contracts; async-capable; auto docs | 1–2 |
| PostgreSQL | Users, dataset metadata, analyses, steps, models, reports | Relational integrity for application state | 1 |
| S3 | Original files, Parquet copies, charts, reports, model artifacts | Large binary objects do not belong in a relational DB | 3 |
| DuckDB | Analytical execution over one dataset version | Fast columnar SQL over Parquet, embedded, isolated from app DB | 4 |
| LangGraph | Stateful multi-step agent workflow with branching and retries | Explicit, testable control flow instead of free-running agents | 5 |
| LLMProvider | Provider-agnostic structured LLM calls (Anthropic, OpenAI-compatible, offline fake): intent routing, `AnalysisPlan` planning, grounded narrative | Swap providers by configuration; deterministic fake provider for tests and key-less demos; model output always validated before use (ADR-009, ADR-025) | 6 |
| scikit-learn (+ skops) | Allowlisted classification/regression pipelines, evaluation, pickle-free model files | Standard, explainable tabular ML; deterministic and bounded (ADR-026) | 7 |
| MLflow | Experiment tracking (runs, params, metrics, lineage tags) and model artifacts | ML lifecycle and reproducibility; separate from LLM observability (ADR-011) | 7 |
| Langfuse | Per-workflow traces: nodes, LLM generations (tokens, latency, attempts), retries, error categories, MLflow link; metadata only, optional, non-fatal | LLM-specific observability that APM tools lack (ADR-012, ADR-027) | 8 |
| Redis + Celery | Background job queue with retries | Analyses/training take longer than an HTTP request should | 9 |
| React frontend | Upload, ask, track, inspect results | Usable demo for non-API users | 10 |
| AWS (S3, ECR, IAM, EC2, CloudWatch) | Hosting | Realistic cloud deployment | 12 |
| GitHub Actions | CI (lint, types, tests, build) and CD (ECR push, deploy) | Every change is verified before deploy | 13 |
| Terraform | Declarative AWS infrastructure | Reproducible, reviewable infrastructure | 14 |

## 4. Backend layering

```text
api/routes      HTTP only: parse/validate, call a service, map to response schema
   │
services/       business logic; no FastAPI or Celery imports
   │
db/repositories all SQL; every user-facing query is scoped by owner_id
db/models       SQLAlchemy ORM models
```

Rules that keep the code base clean:

- Routes never touch the ORM session directly. They call services.
- Services receive their dependencies (repositories, storage, LLM provider) through
  constructor or function arguments. FastAPI `Depends` and Celery tasks do the wiring, so
  services are unit-testable with fakes.
- `agents/` orchestrates. It calls `services/` for real work and `llm/` for language work.
- `core/` imports only from `schemas/` (plain Pydantic models that import nothing from the app), so there are no circular dependencies.

Planned module map (created in the phase noted, not as empty placeholders):

| Package | Key modules | Phase |
|---|---|---|
| `core/` | `config.py`, `logging.py`, `middleware.py`, `errors.py`, `security.py` | 1–2 |
| `db/` | `base.py`, `database.py`, `models/*.py`, `repositories/*.py`; migrations in `backend/migrations/` | 1–3 |
| `api/` | `routes/health.py`, `auth.py`, `datasets.py`, `analyses.py`, `models.py`, `reports.py`, `dependencies.py` | 1–9 |
| `services/storage` | `base.py` (ObjectStorage protocol, key validation), `keys.py`, `s3.py`, `init_bucket.py` | 3 |
| `services/data` | `formats.py`, `errors.py`, `uploads.py` (receive and sniff), `ingestion.py`, `profiling.py`; use cases in `services/datasets.py` | 3 |
| `services/analysis` | `plan.py` (DSL), `types.py`, `compiler.py`, `executor.py` (DuckDB sandbox), `results.py`, `service.py` (`AnalysisEngine`), `errors.py` | 4 |
| `agents/` | `state.py`, `models.py`, `planner.py` (Planner protocol, LLM and deterministic planners), `routing.py` (intent routing), `outputs.py` (the only model-produced structures), `prompts.py` (versioned prompts), `narrative.py` + `grounding.py` (grounded report), `demo.py` (offline demo model), `tools.py` (owner-bound tools), `nodes.py`, `graph.py` (topology + routing), `visualization.py`, `report.py`, `workflow.py` (wiring). ML route in Phase 7 | 5–7 |
| `llm/` | `base.py` (LLMProvider protocol), `factory.py` (the only provider switch), `providers/anthropic.py`, `providers/openai_compatible.py`, `providers/fake.py`, `structured.py` (parsing, call records), `schema.py` (constrained-decoding schema derivation), `prompting.py` (data blocks), `errors.py` | 6 |
| `services/ml` | `plan.py` (MLPlan DSL), `validation.py`, `preparation.py`, `estimators.py` (allowlist + pipelines), `metrics.py`, `training.py`, `isolation.py` (killable training process), `artifacts.py` (skops + hash), `tracking.py` (MLflow), `results.py`, `service.py` (`MLService`: train, predict) | 7 |
| `observability/` | `base.py` (Tracer/WorkflowTrace protocols, no-op), `redaction.py` (metadata allowlist, SDK mask), `errors.py` (error categories), `langfuse_tracer.py` (the only Langfuse SDK user), `factory.py`; the agent side is `agents/observation.py` (guarded node/trace helpers) | 8 |
| `workers/` | `celery_app.py`, `tasks.py` | 9 |

## 5. Data model

Implemented with SQLAlchemy 2.0 + Alembic (Phases 1–7). All primary keys are UUIDs and
all timestamps are `timestamptz` in UTC.

```mermaid
erDiagram
    users ||--o{ datasets : owns
    users ||--o{ analyses : requests
    datasets ||--|{ dataset_versions : has
    dataset_versions ||--o{ analyses : "analysed by"
    analyses ||--o{ analysis_steps : "consists of"
    analyses ||--o{ artifacts : produces
    analyses ||--o| reports : "summarised by"
    users ||--o{ ml_models : owns
    datasets ||--o{ ml_models : "models of"
    dataset_versions ||--o{ ml_models : "trained on"

    users {
        uuid id PK
        string email UK "stored lower-cased"
        string hashed_password "argon2"
        bool is_active
        timestamptz created_at
        timestamptz updated_at
    }
    datasets {
        uuid id PK
        uuid owner_id FK
        string name
        string description
        timestamptz created_at
        timestamptz updated_at
    }
    dataset_versions {
        uuid id PK
        uuid dataset_id FK
        int version_number "unique per dataset"
        string original_filename "display only, sanitised"
        string file_format "csv or xlsx"
        string content_type "canonical, from sniffing"
        bigint size_bytes
        string sha256
        string original_object_key
        string parquet_object_key
        bigint parquet_size_bytes
        int row_count
        int column_count
        jsonb column_schema
        string profiling_status "pending, completed, failed"
        jsonb profile
        string profiling_error
        timestamptz profiled_at
        timestamptz created_at
    }
    analyses {
        uuid id PK
        uuid owner_id FK
        uuid dataset_version_id FK
        text question
        string status "queued, running, completed, failed"
        jsonb plan
        jsonb result
        string error_code
        string celery_task_id
        string trace_id "Langfuse (derived from the workflow id)"
        timestamptz created_at
        timestamptz started_at
        timestamptz completed_at
    }
    analysis_steps {
        uuid id PK
        uuid analysis_id FK
        int step_order
        string agent
        string status
        jsonb input
        jsonb output
        string error
        int duration_ms
    }
    artifacts {
        uuid id PK
        uuid analysis_id FK
        uuid owner_id FK
        string kind "chart, table, report, model"
        string object_key
        string content_type
        bigint size_bytes
        jsonb metadata
    }
    reports {
        uuid id PK
        uuid analysis_id FK "unique"
        uuid owner_id FK
        string title
        text summary
        jsonb content
        string object_key
    }
    ml_models {
        uuid id PK
        uuid owner_id FK
        uuid dataset_id FK
        uuid dataset_version_id FK
        uuid workflow_id "nullable"
        string plan_version "ml-plan-v1"
        string task_type "classification, regression"
        string target_column
        string model_family "allowlisted"
        string selection_metric
        jsonb plan
        jsonb feature_schema "checked at inference"
        jsonb class_labels
        jsonb test_metrics
        jsonb evaluation
        string mlflow_experiment_id
        string mlflow_run_id UK
        string artifact_sha256 "verified before loading"
        bigint artifact_size_bytes
        string app_version
        timestamptz created_at
    }
```

Design notes:

- **`owner_id` is denormalised** onto every user-facing resource (datasets, analyses,
  artifacts, reports, experiments, models). Every lookup is then
  `WHERE id = :id AND owner_id = :current_user`, and a missing or foreign resource returns
  `404`. This makes authorization bugs structurally hard to write (see [security.md](security.md)).
- **Dataset versions are immutable.** Re-uploading creates a new version, so analyses and
  models stay reproducible against the exact data they used. A database trigger enforces this
  (ADR-021). Versions carry no `owner_id` of their own; every query reaches them through
  their dataset's `owner_id`.
- **Large content lives in S3.** PostgreSQL stores object keys, hashes and compact JSON
  summaries (profile, plan, result tables capped in size).
- **ML (Phase 7):** MLflow owns experiments, runs and model files (in S3 via the MLflow
  server); `ml_models` keeps only ownership, the exact dataset version, the feature schema,
  metrics and the run id plus artifact hash. Rows are immutable (trigger, migration 0004).
  The planned `ml_experiments` table was not needed: MLflow's parent/child runs record the
  candidates.
- Indexes: `(owner_id, created_at DESC)` on list endpoints, `analyses.status`,
  `analysis_steps(analysis_id, step_order)` unique, `dataset_versions(dataset_id, version_number)` unique.

## 6. Delivery pipeline (CI/CD)

Implemented in Phase 13.

```mermaid
flowchart LR
    dev[Developer push / PR] --> gh[GitHub]
    gh --> ci

    subgraph ci["CI workflow (every push and PR)"]
        direction TB
        lint[Ruff lint + format check] --> types[MyPy]
        types --> tests["Pytest: unit, integration, API<br/>Postgres and Redis service containers"]
        tests --> build[Docker build verification]
        fe[Frontend typecheck + build]
        tf[terraform fmt + validate]
    end

    ci -- "all green, main branch only" --> cd

    subgraph cd["CD workflow"]
        direction TB
        oidc["Assume AWS role via GitHub OIDC<br/>no stored AWS keys"] --> push["Build and push images to ECR<br/>tags: git SHA + semver"]
        push --> deploy["Deploy: update EC2 via SSM<br/>pull the tagged images, restart"]
        deploy --> smoke["Smoke test /health and /ready"]
    end
```

Deployment only runs after CI succeeds on `main`. Images are tagged with the immutable git
SHA, so every deploy can be traced back to an exact commit and rolled back.

## 7. Related documents

- [agents.md](agents.md): LangGraph topology, state, nodes, planner and tool boundaries
- [data-pipeline.md](data-pipeline.md): upload, storage layout, profiling
- [analytics-engine.md](analytics-engine.md): AnalysisPlan DSL, compiler, DuckDB sandbox, limits
- [ml-pipeline.md](ml-pipeline.md): ML workflow and MLflow
- [observability.md](observability.md): logging, Langfuse, metrics
- [security.md](security.md): threat model and controls
- [aws.md](aws.md): deployment architecture
- [api.md](api.md): API contract
- [testing.md](testing.md): test strategy and evaluation framework
- [decisions.md](decisions.md): architecture decision records
