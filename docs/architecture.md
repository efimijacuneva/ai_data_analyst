# Architecture

> **Status:** the backend described here is implemented, including background jobs
> ([jobs.md](jobs.md)), and so is the web UI ([frontend/README.md](../frontend/README.md)).
> Cloud deployment and CI/CD are designed but not built; see
> [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).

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
        auth[Auth: JWT, ownership checks, rate limits]
        routes[REST routes /api/v1]
        ingest["Datasets: validate, ingest to Parquet,<br/>profile (deterministic, at upload)"]
        svc[Jobs, analysis engine, models]
    end

    subgraph async_layer["Background processing"]
        redis[(Redis<br/>Celery broker, counters)]
        worker[Celery worker]
        subgraph agent_graph["LangGraph workflow (one graph; LLM calls marked *)"]
            route["Router *"]
            ctx[Dataset context<br/>stored schema + profile]
            plan["Analysis planner *<br/>AnalysisPlan"]
            val[Validator + answer rules]
            exe[Executor]
            mlp["ML planner *<br/>MLPlan"]
            mlt[ML validator + trainer]
            viz[Visualization<br/>deterministic]
            rep["Report: key metrics +<br/>grounded narrative *"]
        end
    end

    subgraph data_layer["State and storage"]
        pg[(PostgreSQL<br/>users, datasets, jobs, models)]
        s3[("S3<br/>files, Parquet, job documents,<br/>model artifacts")]
        duck[[DuckDB<br/>in-process, read-only, per query]]
        skl[[scikit-learn<br/>isolated training process]]
    end

    subgraph obs["Observability"]
        mlflow[MLflow<br/>runs, metrics, model artifacts]
        langfuse[Langfuse, optional<br/>traces, generations, tokens]
        logs[Structured JSON logs]
    end

    llm{{LLM provider<br/>behind the LLMProvider interface}}

    user --> ui --> routes
    routes --> auth
    auth --> ingest & svc
    ingest --> pg & s3
    svc --> pg & s3
    svc -- "job id" --> redis --> worker --> route
    route --> ctx
    ctx --> plan --> val --> exe --> viz --> rep
    ctx --> mlp --> mlt --> viz
    val -. "invalid: repair" .-> plan
    exe --> duck
    duck -. reads Parquet copy .-> s3
    mlt --> skl --> mlflow
    route & plan & mlp & rep -. "structured calls" .-> llm
    worker --> pg & s3
    agent_graph -. "traces (metadata only)" .-> langfuse
    langfuse -. mlflow_run_id .-> mlflow
    api_layer & async_layer -. logs .-> logs
```

Only the steps marked * call the language model, and each returns a validated structure
(a route, a plan, a narrative). Everything else is deterministic code: profiling runs once at
upload, charts and key metrics are derived from the computed result, and every number comes
from DuckDB or scikit-learn. In AWS the JSON logs would go to CloudWatch (planned,
[aws.md](aws.md)).

### Request lifecycle, in short

1. The **API** authenticates the user and validates input. A question becomes a **job**:
   the question is stored in **S3**, a `queued` job row in **PostgreSQL**, the job id is
   published to **Redis**, and the API returns `202` ([jobs.md](jobs.md)).
2. A **Celery worker** claims the job (exactly once) and runs the **LangGraph** workflow for
   the job's owner. The LLM turns the question into a *structured plan* (validated Pydantic
   objects). Deterministic code runs the plan on **DuckDB** (analytics) or **scikit-learn**
   (ML) and picks a chart. The LLM may then explain the computed facts; that text is
   grounding-checked and replaced by a fact-only summary if it cannot be verified
   ([agents.md](agents.md)).
3. The outcome (result or failure details) is stored in S3 and the job's final state in
   PostgreSQL. The client polls `GET /jobs/{id}` and then reads `GET /jobs/{id}/result`.
4. Each workflow is one **Langfuse** trace (its id derived from the workflow id): every
   node, LLM call (generation), retry/repair and the outcome, as metadata only, exported in
   the background so tracing can never fail or slow a job. Each ML run is logged in
   **MLflow**; the trace and the job carry the MLflow run id and the run carries the
   workflow id ([observability.md](observability.md)).

## 3. Component responsibilities

| Component | Responsibility | Why it exists | Status |
|---|---|---|---|
| FastAPI app | HTTP API, auth, validation, OpenAPI | Typed request/response contracts; async-capable; auto docs | implemented |
| PostgreSQL | Users, dataset metadata, jobs (durable state machine), model references | Relational integrity for application state | implemented |
| S3 | Original files, Parquet copies, job questions and outcome documents (results, chart specs, report data), model artifacts (via MLflow) | Large binary objects do not belong in a relational DB | implemented |
| DuckDB | Analytical execution over one dataset version | Fast columnar SQL over Parquet, embedded, isolated from app DB | implemented |
| LangGraph | Stateful multi-step agent workflow with branching and retries | Explicit, testable control flow instead of free-running agents | implemented |
| LLMProvider | Provider-agnostic structured LLM calls (Anthropic, OpenAI-compatible, offline fake): intent routing, `AnalysisPlan` planning, grounded narrative | Swap providers by configuration; deterministic fake provider for tests and key-less demos; model output always validated before use (ADR-009, ADR-025) | implemented |
| scikit-learn (+ skops) | Allowlisted classification/regression pipelines, evaluation, pickle-free model files | Standard, explainable tabular ML; deterministic and bounded (ADR-026) | implemented |
| MLflow | Experiment tracking (runs, params, metrics, lineage tags) and model artifacts | ML lifecycle and reproducibility; separate from LLM observability (ADR-011) | implemented |
| Langfuse | Per-workflow traces: nodes, LLM generations (tokens, latency, attempts), retries, error categories, MLflow link; metadata only, optional, non-fatal | LLM-specific observability that APM tools lack (ADR-012, ADR-027) | implemented |
| Redis + Celery | Job queue (job ids only) and workers that run the workflow; bounded retries; execution only, state stays in PostgreSQL. Redis also holds the shared rate-limit and LLM-usage counters | Workflows take longer than an HTTP request should (ADR-010, ADR-028, ADR-030) | implemented |
| React frontend (nginx) | Sign-in, upload, ask, follow and cancel jobs, inspect results, models and predictions; charts from backend specs; `/api` proxied on the same origin | Usable product for non-API users; strict CSP, no secrets in the browser (ADR-014, ADR-029) | implemented |
| AWS (S3, ECR, IAM, EC2, CloudWatch) | Hosting | Realistic cloud deployment | planned |
| GitHub Actions | CI (lint, types, tests, build) and CD (ECR push, deploy) | Every change is verified before deploy | planned |
| Terraform | Declarative AWS infrastructure | Reproducible, reviewable infrastructure | planned |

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

Module map (modules exist only once implemented; no empty placeholders):

| Package | Key modules | Status |
|---|---|---|
| `core/` | `config.py`, `logging.py`, `middleware.py`, `errors.py`, `security.py`, `admission.py` (slots shared through Redis, leases, revocation), `isolation.py` (heavy steps in killable child processes) | implemented |
| `db/` | `base.py`, `database.py`, `models/*.py`, `repositories/*.py`; migrations in `backend/migrations/` | implemented |
| `api/` | `routes/health.py`, `auth.py`, `datasets.py`, `analysis.py` (engine), `jobs.py`, `models.py`, `dependencies.py` | implemented |
| `services/storage` | `base.py` (ObjectStorage protocol, key validation), `keys.py`, `s3.py`, `init_bucket.py` | implemented |
| `services/data` | `formats.py`, `errors.py`, `uploads.py` (receive and sniff), `ingestion.py`, `profiling.py`, `processing.py` (parse, Parquet copy and profile, in a child process); use cases in `services/datasets.py` | implemented |
| `services/analysis` | `plan.py` (DSL), `types.py`, `compiler.py`, `executor.py` (DuckDB sandbox), `results.py`, `service.py` (`AnalysisEngine`), `errors.py` | implemented |
| `agents/` | `state.py`, `models.py`, `planner.py` (Planner protocol, LLM and deterministic planners), `routing.py` (intent routing), `outputs.py` (the only model-produced structures), `prompts.py` (versioned prompts), `narrative.py` + `grounding.py` (grounded report), `demo.py` (offline demo model), `tools.py` (owner-bound tools), `nodes.py`, `graph.py` (topology + routing), `visualization.py`, `report.py`, `workflow.py` (wiring), `outcome.py` (the published job outcome); the ML route | implemented |
| `llm/` | `base.py` (LLMProvider protocol), `factory.py` (the only provider switch), `providers/anthropic.py`, `providers/openai_compatible.py`, `providers/fake.py`, `structured.py` (parsing, call records), `schema.py` (constrained-decoding schema derivation), `prompting.py` (data blocks), `errors.py` | implemented |
| `services/ml` | `plan.py` (MLPlan DSL), `validation.py`, `preparation.py`, `estimators.py` (allowlist + pipelines), `metrics.py`, `training.py`, `isolation.py` (killable training process), `artifacts.py` (skops + hash), `tracking.py` (MLflow), `results.py`, `service.py` (`MLService`: train, predict) | implemented |
| `observability/` | `base.py` (Tracer/WorkflowTrace protocols, no-op), `redaction.py` (metadata allowlist, SDK mask), `errors.py` (error categories), `langfuse_tracer.py` (the only Langfuse SDK user), `factory.py`; the agent side is `agents/observation.py` (guarded node/trace helpers) | implemented |
| `workers/` | `celery_app.py` (configuration, task names, queues), `queue.py` (publishing: job id only), `tasks.py` (the two thin tasks), `runner.py` (`JobRunner`: claim, run the workflow, record), `worker.py` + `main.py` (worker process), `reconcile.py`; job use cases in `services/jobs.py`, state machine in `db/repositories/jobs.py` | implemented |

## 5. Data model

Implemented with SQLAlchemy 2.0 + Alembic (migrations 0001–0005). All primary keys are
UUIDs and all timestamps are `timestamptz` in UTC.

```mermaid
erDiagram
    users ||--o{ datasets : owns
    users ||--o{ jobs : submits
    datasets ||--|{ dataset_versions : has
    datasets ||--o{ jobs : "asked about"
    dataset_versions ||--o{ jobs : "pinned to"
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
    jobs {
        uuid id PK
        uuid owner_id FK "immutable"
        uuid dataset_id FK
        uuid dataset_version_id FK "pinned at submission"
        string job_type "analysis, ml"
        string status "queued, running, succeeded, failed, cancelled"
        uuid workflow_id UK "Langfuse trace id and MLflow tag derive from it"
        string request_id
        string celery_task_id
        string worker_hostname
        int retry_count
        bool cancellation_requested
        string error_code
        string error_message_safe
        string result_reference "object key of the stored outcome"
        uuid model_id "ml jobs"
        string mlflow_run_id "ml jobs"
        timestamptz created_at
        timestamptz enqueued_at
        timestamptz started_at
        timestamptz completed_at
        timestamptz updated_at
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

- **`owner_id` is denormalised** onto every user-facing resource (datasets, jobs, models). Every lookup is then
  `WHERE id = :id AND owner_id = :current_user`, and a missing or foreign resource returns
  `404`. This makes authorization bugs structurally hard to write (see [security.md](security.md)).
- **Dataset versions are immutable.** Re-uploading creates a new version, so jobs and
  models stay reproducible against the exact data they used. A database trigger enforces this
  (ADR-021). Versions carry no `owner_id` of their own; every query reaches them through
  their dataset's `owner_id`.
- **Large content lives in S3.** PostgreSQL stores object keys, hashes and compact JSON
  summaries (profile, plan, result tables capped in size).
- **Jobs** hold state and references only: the question and the outcome (plans, results,
  chart specs, report) are JSON documents in S3 under the dataset's prefix. The status column
  follows an explicit state machine enforced by conditional updates and a trigger, which also
  keeps owner and identity immutable (migration 0005, [jobs.md](jobs.md)). Separate
  artifact/report tables are not needed: charts are specs inside the outcome document.
- **ML:** MLflow owns experiments, runs and model files (in S3 via the MLflow
  server); `ml_models` keeps only ownership, the exact dataset version, the feature schema,
  metrics and the run id plus artifact hash. Rows are immutable (trigger, migration 0004).
  The planned `ml_experiments` table was not needed: MLflow's parent/child runs record the
  candidates. `ml_models.workflow_id` is unique when set (one model per workflow run).
- Indexes: `(owner_id, created_at)` on list endpoints, `jobs.status`, `jobs.dataset_id`,
  `jobs.celery_task_id`, unique `jobs.workflow_id`, `dataset_versions(dataset_id, version_number)` unique.

## 6. Delivery pipeline (CI/CD)

**CI is implemented** ([.github/workflows/ci.yml](../.github/workflows/ci.yml), ADR-016): every
push and pull request runs the same checks as `make check`, in the same Compose containers.
**CD is planned** with the AWS deployment ([aws.md](aws.md)).

```mermaid
flowchart LR
    dev[Developer push / PR] --> gh[GitHub]
    gh --> ci

    subgraph ci["CI workflow (implemented; every push and PR)"]
        direction TB
        subgraph be[backend job]
            direction TB
            cfg[Compose config check] --> lint[Ruff lint + format check]
            lint --> types[MyPy strict]
            types --> tests["Pytest: unit, API, integration<br/>PostgreSQL + S3 emulator via Compose"]
            tests --> alembic[alembic check] --> evals[Evaluation, 43 cases, offline]
        end
        fe["frontend job<br/>format, lint, typecheck, tests, nginx image"]
        img["images job<br/>backend runtime, MLflow"]
    end

    ci -- "green, then by hand" --> cd

    subgraph cd["Release and deployment: the owner's laptop, aws login session (ADR-037)"]
        direction TB
        push["release.ps1: build if new, scan, push to ECR<br/>tag sha-commit, immutable"] --> smoke["pull by digest, scan again,<br/>smoke the production stack"]
        smoke --> deploy["deploy.ps1: SSM document on the instance<br/>install by digest, drained switch, verify"]
    end
```

CI uses no secrets: the stack gets throwaway credentials per run, the LLM is the offline fake
provider, permissions are read-only, and nothing is deployed. No CI job holds AWS access (the
account's Free plan refuses the OIDC provider that would need, and a stored key is ruled out):
the owner releases and deploys from the laptop, with images tagged by the immutable git SHA so
every deploy traces back to an exact commit and can be rolled back.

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
