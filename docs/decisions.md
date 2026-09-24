# Architecture Decision Records

Each record gives the context, the decision, the alternatives considered and the
consequences. **Accepted** means the decision is final unless new information appears.
**Proposed** means it will be confirmed in the phase noted.

## Why each technology? (summary)

| Technology | Problem it solves here | ADR |
|---|---|---|
| FastAPI | Typed HTTP API with validation and OpenAPI docs generated from code | 003 |
| PostgreSQL | Relational application state with integrity constraints | 004 |
| S3 | Durable, cheap storage for large files (datasets, charts, models, reports) | 005 |
| DuckDB | Fast, embeddable, sandboxable SQL over Parquet for analysis | 007 |
| Redis | Celery message broker / result backend | 010 |
| Celery | Background jobs with retries and time limits for long analyses | 010 |
| LangGraph | Explicit, stateful, testable multi-step agent workflow | 008 |
| MLflow | Experiment tracking, model artifacts and model registry | 011 |
| Langfuse | LLM/agent traces, token usage, cost, latency, evaluation scores | 012 |
| Docker | Same runtime everywhere: laptop, CI, AWS | 002 |
| ECR | Private image registry, IAM-integrated, next to the compute | 015 |
| AWS | Hosts the deployment; S3/IAM/CloudWatch are industry standard | 015 |
| Terraform | Reproducible, reviewable infrastructure | 017 |
| GitHub Actions | CI/CD next to the code, OIDC to AWS without stored keys | 016 |

---

## ADR-001: Repository layout (monorepo)
**Status:** Accepted · Phase 0

**Context.** The brief proposes a layout with a nested `ai-data-analyst/` folder, a top-level
`ml/` package, and a single root `Dockerfile`.

**Decision.**
- The repository root **is** the project, with no extra nested folder. The Git repo already exists at this root.
- ML training/evaluation/inference code lives in `backend/app/services/ml/`, **not** in a top-level `ml/` folder.
- Each deployable gets its own Dockerfile: `backend/Dockerfile` (used by the API and the worker) and `frontend/Dockerfile`. `docker-compose.yml` stays at the root.
- No empty placeholder modules. Modules are created in the phase that implements them.

**Why.** The Celery worker imports and runs the ML code, so the ML code must be part of the
installable backend package. A separate top-level `ml/` would need its own packaging or
`sys.path` hacks. One Dockerfile per deployable follows the convention and keeps build
contexts small.

**Consequences.** One Python package (`app`) with one dependency set. If offline research
notebooks are ever added, they would go in a separate `notebooks/` folder that the app does not import.

## ADR-002: Python 3.12 in Docker as the reference runtime
**Status:** Accepted · Phase 0

**Context.** The development machine has Python 3.10 only, no Node.js and no Terraform. Global
installs are not allowed.

**Decision.** Target Python **3.12**. Docker is the reference runtime for the app, the tests,
the frontend build (Node container) and Terraform validation (HashiCorp container). A local
3.12 virtual environment is optional for IDE support.

**Consequences.** Docker Desktop must be running for any test or verification step. CI uses the same images.

## ADR-003: FastAPI for the HTTP API
**Status:** Accepted

Pydantic v2 request/response models give validation and an OpenAPI spec generated from the
code. Dependency injection (`Depends`) keeps auth and sessions testable.
*Alternatives:* Django REST Framework (heavier, ORM-coupled), Flask (manual validation and docs).

## ADR-004: PostgreSQL + SQLAlchemy 2.0 (sync) + Alembic; UUID keys
**Status:** Accepted · Phase 1

**Decision.** Use **synchronous** SQLAlchemy 2.0 with the `psycopg` (v3) driver in both the API
and the worker. FastAPI runs sync endpoints in its thread pool. Alembic owns every schema
change. Primary keys are UUIDv4.

**Why sync?** Celery tasks are synchronous, and pandas, DuckDB and scikit-learn are CPU-bound and
blocking. One session model shared by API and worker avoids maintaining two data-access paths
(async for the API, sync for the worker). The API's load profile is small CRUD, not thousands
of concurrent connections.
*Alternative:* async SQLAlchemy in the API. It is revisited only if profiling shows thread-pool pressure.

**Why UUIDs?** IDs appear in URLs and S3 keys. Non-sequential IDs don't leak counts, and they
can be generated before the insert (for example, the S3 key is known before the row exists).

## ADR-005: S3 for files, behind an `ObjectStorage` interface; S3-compatible emulator locally
**Status:** Accepted (emulator image: **Proposed**, pinned in Phase 3)

**Decision.** All file bytes go to S3 through a small `ObjectStorage` protocol with a boto3
implementation. Locally, `S3_ENDPOINT_URL` points boto3 at an S3-compatible container. On
AWS it is unset and the IAM role provides credentials. PostgreSQL stores only keys and metadata.

**Why.** It keeps large binaries out of the database, gives cheap and durable storage and
presigned URLs, and uses one code path for local and cloud, so local development does not
fake the integration.

**Open point.** MinIO's community distribution changed in 2025. In Phase 3 we choose and pin
a maintained S3-compatible image (MinIO build, or an alternative such as those Langfuse's own
compose uses) and verify it works with boto3.

## ADR-006: Store a normalised Parquet copy per dataset version
**Status:** Accepted · Phase 3

Keep the original upload unchanged (audit) plus a typed Parquet copy used by DuckDB, the profiler
and ML. Parsing happens once, at upload. Dataset versions are immutable.

## ADR-007: The LLM emits a validated plan DSL; our code compiles it to DuckDB SQL
**Status:** Accepted · Phase 4 (the **core safety decision**)

**Context.** The brief requires "generate SQL or analytical operations" while forbidding
arbitrary LLM SQL and code execution.

**Decision.** The LLM outputs an `AnalysisPlan`: a Pydantic model limited to allowlisted
operations (filters, group-by, time buckets, aggregations, derived arithmetic between two
columns, order/limit, comparisons). A validator checks it against the dataset schema. A
compiler generates the SQL with quoted identifiers from the schema and bound parameter
values. DuckDB runs it in-memory with external access disabled and time, memory and row limits.

*Alternatives considered.*
1. *LLM writes SQL, and a parser (for example sqlglot) checks that it is SELECT-only.* Rejected as
   the primary path: the attack surface is the whole SQL dialect (table functions such as
   `read_csv`, extensions, pragmas). Blocklist-style validation fails open.
2. *LLM writes pandas code.* Rejected: this is arbitrary code execution.

**Consequences.** Questions outside the DSL cannot be answered. The system says so rather than
improvising. The DSL grows deliberately, one reviewed operation at a time. The compiled SQL is
stored with each result for auditability.

## ADR-008: LangGraph with mostly-deterministic nodes
**Status:** Accepted · Phase 5

LangGraph gives an explicit state machine (typed state, conditional edges, bounded retry
loops) that is easy to unit-test node by node and to trace. Only the orchestrator, the
analysis planner and the report writer call the LLM. Profiling, validation, execution,
charting and ML are plain Python.
*Alternatives:* a hand-rolled loop (loses checkpointing and graph visualisation), autonomous
tool-calling agents (non-deterministic control flow, harder to secure and test).

## ADR-009: `LLMProvider` abstraction with a deterministic fake
**Status:** Accepted · Phase 6

A small interface: `generate_structured(messages, schema: type[BaseModel]) -> (BaseModel, Usage)`
and `generate_text(...)`. It is implemented for Anthropic and for OpenAI-compatible APIs, and
selected with `LLM_PROVIDER`. A `FakeLLMProvider` returns scripted outputs for tests and
offline demos. Providers return token usage so tracing can report real numbers. Retries with
backoff apply to transient errors, and schema-validation failures trigger a bounded re-ask.

## ADR-010: Redis + Celery for background work
**Status:** Accepted · Phase 9

Analyses and training take seconds to minutes, so `POST /analyses` returns `202` and a worker does the work.
Celery provides retries with backoff for transient errors, soft and hard time limits,
`acks_late` so a crashed worker doesn't lose tasks, and a mature ecosystem. Redis is the
broker and result backend. It is simple and cheap, and the same service can cache.
*Alternatives:* FastAPI `BackgroundTasks` (in-process: lost on restart, no retries), RQ (simpler,
but fewer features), SQS (would be the AWS-native choice; the local emulation cost isn't worth it here).
PostgreSQL remains the source of truth for analysis status. Celery's result backend is not used for that.

## ADR-011: MLflow tracking server with a Postgres backend and S3 artifacts
**Status:** Accepted · Phase 7

A real tracking server (not local `mlruns/` files) so that the API, the worker and the MLflow
UI all see the same runs, and the Model Registry is available (it needs a database backend).
MLflow uses its own database in the same Postgres instance, separate from the app schema.

## ADR-012: Langfuse, self-hosted as an optional Compose profile; no-op when disabled
**Status:** Accepted · Phase 8

Langfuse v3 needs web and worker containers, PostgreSQL, ClickHouse, Redis and S3-compatible
blob storage. Bundling all of that into the default stack doubles its footprint. So it runs
under `docker compose --profile observability`, following the official compose file. The
app's tracing wrapper does nothing when `LANGFUSE_ENABLED=false`. Langfuse Cloud is an
alternative, but only with the owner's approval, since it sends data to a third party.

## ADR-013: Authentication and authorization
**Status:** Accepted · implemented in Phase 2

- **Passwords:** Argon2id via `pwdlib`, because `passlib` is unmaintained. argon2-cffi defaults
  follow the RFC 9106 low-memory profile. `verify_and_update` rehashes on login when parameters
  change. Policy: 12–128 characters, no composition rules (NIST SP 800-63B).
- **Tokens:** short-lived JWT access tokens (PyJWT, HS256). The algorithm is pinned in config
  *and* passed explicitly at decode, and all of `sub`, `exp`, `iat`, `nbf`, `iss`, `aud`, `jti`
  and `type` are required. JSON login plus `HTTPBearer`, not OAuth2 password-form, so the API
  stays JSON-only and Swagger's *Authorize* still works. No refresh tokens in v1: the user logs
  in again when a token expires. `jti` makes a later denylist possible.
- **Per-request user check:** every authenticated request loads the user, so a token for a
  deleted or disabled account stops working immediately. That costs one primary-key lookup.
- **Enumeration:** login responses and timing are identical for unknown email and wrong
  password (a dummy hash is verified). Registration returns `409` for an existing email: an
  accepted trade-off, since hiding it requires an email-verification flow.
- **Emails** are normalised to lower case by the service and enforced by a `CHECK` constraint,
  which makes the unique constraint effectively case-insensitive without the `citext` extension.
- **Authorization:** resource ownership is enforced in the repository layer (`owner_id` scoping),
  and foreign resources return `404`. The `CurrentUser` dependency is the only way routes get the caller.
- **Frontend** (Phase 10): the token is kept in memory plus `sessionStorage`. This trade-off is
  documented; httpOnly cookies with CSRF protection are the hardening path.

## ADR-014: React + TypeScript + Vite frontend, built in Docker, served by nginx
**Status:** Accepted · Phase 10

A typed SPA that talks only to the documented API. It is built in a multi-stage Docker image
(Node for the build stage, nginx for serving), so no local Node install is needed.
*Alternative:* Streamlit (faster to build, but couples the UI to Python and doesn't show a real
client/API separation).

## ADR-015: AWS: single EC2 host running Compose, images from ECR
**Status:** **Proposed** · to be confirmed in Phase 12

See [aws.md](aws.md). It uses the same images, IAM role pattern, S3 and CloudWatch as an
ECS design, with far fewer moving parts and lower cost. The upgrade path to RDS, ElastiCache
and ECS Fargate is documented. Requires the owner's approval before any resource is created.

## ADR-016: GitHub Actions with OIDC
**Status:** Accepted · Phase 13

CI on every push and PR (lint, types, tests with service containers, image build). CD only
on `main` after CI passes, authenticating to AWS via OIDC. No AWS keys are stored in GitHub.

## ADR-017: Terraform with S3 remote state
**Status:** Accepted · Phase 14

A flat root module plus small modules only where they remove real duplication. Remote state in
S3 with native lockfile locking (`use_lockfile`, Terraform ≥ 1.10), so no DynamoDB table is needed.
No secrets in variables. Secret *values* are set out-of-band in SSM. `terraform validate`
runs in CI via the official container.

## ADR-018: Python dependency management with uv
**Status:** Accepted (approved by the owner) · Phase 1

`backend/pyproject.toml` (PEP 621) is the single source of dependencies and tool
configuration (ruff, mypy, pytest, coverage). **uv** (pinned image `ghcr.io/astral-sh/uv:0.12.18`)
runs only inside Docker: the Dockerfile copies the binary from the official image, and
`uv.lock` is generated in a container. Nothing is installed on the host. `uv sync --frozen`
fails the build if the lockfile is out of date with `pyproject.toml`.
`[tool.uv] package = false`: the backend is an application run from `/app`, not a library to install.
*Alternative:* `pip` + `pip-tools`-generated `requirements.lock`.

To change dependencies: edit `pyproject.toml`, then regenerate the lock:

```bash
docker run --rm -v "$PWD/backend:/work" -w /work ghcr.io/astral-sh/uv:0.12.18-python3.12-trixie-slim uv lock
```

## ADR-019: Backend foundation conventions
**Status:** Accepted · Phase 1

- **App factory** (`create_app(settings, database)`, started with `uvicorn --factory`):
  importing the module has no side effects, and tests build isolated apps with their own settings and database.
- **Logging:** stdlib `logging` with a custom JSON formatter, `contextvars` for request and
  analysis context, and key-based redaction. No structlog: the stdlib covers what we need
  with one dependency less.
- **Request context** is a **pure ASGI middleware** (not `BaseHTTPMiddleware`), so responses
  are not buffered and streaming downloads work later. It is also the last-resort handler for
  unhandled exceptions, which keeps the request id on 500 responses.
- **Validation errors never echo input** (`input` and `ctx` are stripped), because request bodies can hold passwords.
- **Migrations run in a one-shot `migrate` Compose service**, not in the API entrypoint, so
  multiple API/worker replicas never race to migrate.
- The Alembic folder is `backend/migrations/`. A folder named `alembic/` would shadow the
  installed `alembic` package for mypy and imports.
- **Tests fail loudly** if `TEST_DATABASE_URL` is missing instead of skipping, and refuse any
  database whose name does not end in `_test`.
- **Warnings are errors** in pytest (`filterwarnings = error`). This already caught two
  upcoming breakages during Phase 1: Starlette's test client moving from `httpx` to `httpx2`,
  and Alembic's `path_separator` deprecation.
