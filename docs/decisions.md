# Architecture Decision Records

Each record gives the context, the decision, the alternatives considered and the
consequences. **Accepted** means the decision is final unless new information appears.
**Proposed** means it will be confirmed when that part is built.

## Why each technology? (summary)

| Technology | Problem it solves here | ADR |
|---|---|---|
| FastAPI | Typed HTTP API with validation and OpenAPI docs generated from code | 003 |
| PostgreSQL | Relational application state with integrity constraints | 004 |
| S3 (SeaweedFS locally) | Durable, cheap storage for large files (datasets, charts, models, reports) | 005 |
| DuckDB | Fast, embeddable, sandboxable SQL over Parquet for analysis | 007, 023 |
| Redis | Celery message broker (job ids only; no result backend); shared counters for rate limits and the LLM usage limit | 010, 028, 030 |
| Celery | Executes background jobs; state, retries and limits are owned by the job layer | 010, 028 |
| LangGraph | Explicit, stateful, testable multi-step agent workflow | 008, 024 |
| Anthropic / OpenAI SDKs | Official clients behind one `LLMProvider` interface; timeouts, bounded retries, typed errors | 009, 025 |
| MLflow | Experiment tracking and model artifacts for the ML engine | 011, 026 |
| scikit-learn + skops | Allowlisted, explainable tabular models; pickle-free model files | 026 |
| Langfuse | Per-workflow LLM/agent traces (nodes, generations, tokens, latency, retries), linked to MLflow runs | 012, 027 |
| React, TypeScript, Vite, Recharts | The web UI: typed client for the documented API, charts from backend specs | 014, 029 |
| nginx | Serves the built UI with strict security headers, proxies `/api` (same origin) | 014, 029 |
| Docker | Same runtime everywhere: laptop, CI, AWS | 002 |
| ECR | Private image registry, IAM-integrated, next to the compute | 015 |
| AWS | Hosts the deployment; S3/IAM/CloudWatch are industry standard | 015 |
| Terraform | Reproducible, reviewable infrastructure | 017 |
| GitHub Actions | CI next to the code; no CI identity in AWS: the owner releases and deploys from the laptop | 016, 037 |

---

## ADR-001: Repository layout (monorepo)
**Status:** Accepted · implemented

**Context.** The brief proposes a layout with a nested `ai-data-analyst/` folder, a top-level
`ml/` package, and a single root `Dockerfile`.

**Decision.**
- The repository root **is** the project, with no extra nested folder. The Git repo already exists at this root.
- ML training/evaluation/inference code lives in `backend/app/services/ml/`, **not** in a top-level `ml/` folder.
- Each deployable gets its own Dockerfile: `backend/Dockerfile` (used by the API and the worker) and `frontend/Dockerfile`. `docker-compose.yml` stays at the root.
- No empty placeholder modules. Modules are created when they are implemented.

**Why.** The Celery worker imports and runs the ML code, so the ML code must be part of the
installable backend package. A separate top-level `ml/` would need its own packaging or
`sys.path` hacks. One Dockerfile per deployable follows the convention and keeps build
contexts small.

**Consequences.** One Python package (`app`) with one dependency set. If offline research
notebooks are ever added, they would go in a separate `notebooks/` folder that the app does not import.

## ADR-002: Python 3.12 in Docker as the reference runtime
**Status:** Accepted · implemented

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
**Status:** Accepted · implemented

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

## ADR-005: S3 for files, behind an `ObjectStorage` interface; SeaweedFS as the local emulator
**Status:** Accepted · implemented (emulator chosen after research on 2026-09-24, before implementation)

**Decision.** All file bytes go to S3 through a small `ObjectStorage` protocol with a single
boto3 implementation (`S3ObjectStorage`). Locally, `S3_ENDPOINT_URL` points boto3 at a
**SeaweedFS** container (`chrislusf/seaweedfs:4.47`, pinned). On AWS the variable is unset,
the key variables are empty, and the IAM role provides credentials. The same class and the
same S3 API calls run in both places. PostgreSQL stores only object keys and metadata.

**Why S3.** It keeps large binaries out of the database, gives cheap and durable storage and
presigned URLs, and uses one code path for local and cloud, so local development does not
fake the integration.

**Emulator research (September 2026).**

| Option | Status found | Verdict |
|---|---|---|
| MinIO (community) | Stopped publishing images and binaries in Oct 2025; upstream repo in maintenance mode Dec 2025, **archived Apr 2026**; Docker Hub `minio/minio` now returns 404. Chainguard ships a rebuild (`cgr.dev/chainguard/minio`, used by Langfuse's compose), but on top of a frozen upstream | Rejected: no upstream fixes |
| LocalStack | Since 2026.03 the unified image **requires an account auth token**, even for S3 | Rejected: needs a third-party account and credential just to run tests |
| RustFS | Apache-2.0, MinIO-like UX, but still **alpha** (1.0.0-alpha) | Rejected for now: too immature |
| Garage | AGPL-3.0, stable, very light; needs manual `layout assign`, key and bucket creation through its own CLI | Viable, but more setup and a copyleft licence |
| **SeaweedFS** | Apache-2.0, in production use since 2015, **very active** (4.45–4.47 released Aug 31–Sep 14, 2026); single container (`weed server -s3`) | **Chosen** |

**Verified before adopting it** (throwaway spike with boto3 against 4.47): CreateBucket,
PutObject, GetObject, HeadObject, ListObjectsV2, multipart upload (6 MiB, 5 MiB parts), presigned
GET, and DeleteObjects all work. A **wrong secret is rejected** (`SignatureDoesNotMatch`) and
**anonymous requests get 403**. It uses about 140 MiB of RAM.

**Safety note.** SeaweedFS runs in *allow-all* mode when **no** identity is configured. Compose
therefore makes `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` mandatory (`${VAR:?}`), and
the smoke test asserts that anonymous access is refused.

**Consequences.** SeaweedFS is a local-development and CI dependency only. Nothing in the
application is SeaweedFS-specific: path-style addressing is enabled only when a custom
endpoint is set. S3 features SeaweedFS lacks (object lock, advanced lifecycle rules) are not
used by the app. Langfuse needs its own S3-compatible store; the original plan was to point it
at this SeaweedFS instance. *Revision (observability):* Langfuse keeps the MinIO of its official
compose file (a digest-pinned Chainguard image, inside the optional profile only), so the
optional observability stack shares no store, bucket or credentials with the application and
matches upstream's tested configuration; SeaweedFS remains the application's store.

**Sources:** MinIO archival ([minio/minio#21714](https://github.com/minio/minio/issues/21714),
[Storm Developments, 2026](https://stormdevelopments.ca/blog/minio-s-community-edition-is-archived-what-still-runs-in-2026/));
LocalStack auth token ([LocalStack blog](https://blog.localstack.cloud/2026-upcoming-pricing-changes/));
alternatives ([Rilavek 2026 comparison](https://rilavek.com/resources/self-hosted-s3-compatible-object-storage-2026));
SeaweedFS S3 API and credentials ([wiki](https://github.com/seaweedfs/seaweedfs/wiki/Amazon-S3-API),
[releases](https://github.com/seaweedfs/seaweedfs/releases)); Langfuse compose
([docker-compose.yml](https://github.com/langfuse/langfuse/blob/main/docker-compose.yml)).

## ADR-006: Store a normalised Parquet copy per dataset version
**Status:** Accepted · implemented

Keep the original upload unchanged (audit, sha256 recorded) plus a typed, zstd-compressed Parquet
copy used by DuckDB, the profiler and ML. Parsing happens once, at upload. Both objects live under
the version's own prefix (`datasets/{dataset_id}/versions/{version_id}/original/source.{ext}` and
`…/data.parquet`). Dataset versions are immutable (ADR-021).

## ADR-007: The LLM emits a validated plan DSL; our code compiles it to DuckDB SQL
**Status:** Accepted · **implemented** (the **core safety decision**). Details: [analytics-engine.md](analytics-engine.md)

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
returned with each result for auditability.

**As implemented.** Values are *named* parameters (`$p1…`), so clause order never
matters for correctness. Derived arithmetic supports nested expression trees (bounded depth and
size) rather than only two columns. Schema-aware validation reports every problem at once with
stable codes and JSON paths, which is designed for the planner's repair loop.

## ADR-008: LangGraph with mostly-deterministic nodes
**Status:** Accepted · **implemented** (LangGraph 1.2). Details: [agents.md](agents.md)

LangGraph gives an explicit state machine: typed state, conditional edges and bounded loops,
which is easy to unit-test node by node and to trace. Only the planner, the intent classifier and
the report writer call an LLM. Context loading, validation, execution,
charting and report assembly are plain Python.
*Alternatives:* a hand-rolled loop (loses the explicit graph, checkpointing and visualisation),
autonomous tool-calling agents (non-deterministic control flow, harder to secure and test).

**As implemented.** A Pydantic `WorkflowState` (validated before invoke, append-only reducers
for errors, warnings and steps); nine nodes with all routing in pure functions; one failure
exit (`handle_failure`) with a precise status; the graph compiled once, with per-request,
owner-bound tools passed via LangGraph's typed runtime context; no checkpointer in the request
path (ADR-024). Dependencies it brings: `langchain-core` (which LangGraph builds on, and which
ships the LangSmith client, whose tracing is pinned off) and small helpers. No LLM provider
packages.

## ADR-009: `LLMProvider` abstraction with a deterministic fake
**Status:** Accepted · **implemented** (details and the parsing/grounding rules in ADR-025)

One small interface, `LLMProvider.complete(StructuredRequest) -> LLMResponse`: the request
carries the task, a versioned system prompt, the delimited user message, a JSON schema and an
output cap; the response carries the raw JSON text, a normalised stop reason and token usage.
Parsing and validation happen once, provider-independently (`app/llm/structured.py`), so a
provider only moves text. Implementations: `AnthropicProvider` (official `anthropic` SDK,
Messages API, `output_config.format`) and `OpenAICompatibleProvider` (official `openai` SDK,
Chat Completions, configurable `LLM_BASE_URL`, `response_format` json_schema or json_object),
selected with `LLM_PROVIDER` in `app/llm/factory.py` only. `FakeLLMProvider` (the default)
returns scripted replies for tests and, with the demo responder, answers the registered example
questions offline, so the stack starts and demos without a key.

*Changed from the original sketch:* a single `complete` instead of `generate_structured` +
`generate_text` (the narrative is structured output too), and retries live in the SDKs
(transient errors only) while the bounded re-ask lives in the graph, so the two do not compound.

*Alternatives:* LangChain chat-model wrappers (rejected: a large dependency surface for one call
shape, and less control over errors, retries and what is logged); raw HTTP (rejected: the
official SDKs already provide typed errors, retry/backoff and timeouts); a single provider
(rejected: the brief requires provider independence).

## ADR-010: Redis + Celery for background work
**Status:** Accepted · implemented

Analyses and training take seconds to minutes, so `POST /analyses` returns `202` and a worker does the work.
Celery provides retries with backoff for transient errors, soft and hard time limits,
`acks_late` so a crashed worker doesn't lose tasks, and a mature ecosystem. Redis is the
broker and result backend. It is simple and cheap, and the same service can cache.
*Alternatives:* FastAPI `BackgroundTasks` (in-process: lost on restart, no retries), RQ (simpler,
but fewer features), SQS (would be the AWS-native choice; the local emulation cost isn't worth it here).
PostgreSQL remains the source of truth for analysis status. Celery's result backend is not used for that.

*Implementation (ADR-028):* no result backend at all; the worker uses the **threads** pool
(ML training starts its own killable process, which a daemonic prefork child cannot do), so
Celery's prefork-only time limits are replaced by limits enforced in the job layer; retries
are decided by the job runner, not by `autoretry_for`.

## ADR-011: MLflow tracking server with a Postgres backend and S3 artifacts
**Status:** Accepted · **implemented**

A real tracking server (not local `mlruns/` files) so that the API, the worker and the MLflow
UI all see the same runs. MLflow uses its own database (`mlflow`) in the same Postgres
instance, separate from the app schema, and stores artifacts in the S3 emulator under
`s3://$AWS_S3_BUCKET/mlflow/`, **proxied by the server** (`--serve-artifacts`): API
processes need only the tracking URL, no S3 credentials. The official image lacks the
PostgreSQL and S3 drivers, so `infrastructure/docker/mlflow/Dockerfile` adds pinned
`psycopg[binary]` (psycopg 3, which the image's SQLAlchemy 2.1 uses for `postgresql://`;
`psycopg2-binary` until MLflow 3.16.1) and `boto3` and runs as a non-root user; configuration comes from
environment variables (no password on the command line). Locally the server is bound to
127.0.0.1 with a host-header allowlist and no authentication (authentication is planned for a cloud deployment).

*Changed from the original sketch:* the MLflow **Model Registry is not used**. Registered
model names are global across all users of a tracking server, which would leak model names
between tenants; the owner-scoped `ml_models` table is the application's registry, and the
MLflow run id is its link to the experiment record (ADR-026). The client is `mlflow-skinny`
(tracking client and model format without the server's dependencies); tests use a
temporary SQLite store, the file store being refused by MLflow 3.16.

## ADR-012: Langfuse, self-hosted as an optional Compose profile; no-op when disabled
**Status:** Accepted · implemented

Langfuse v3 needs web and worker containers, PostgreSQL, ClickHouse, Redis and S3-compatible
blob storage. Bundling all of that into the default stack doubles its footprint. So it runs
under `docker compose --profile observability`, following the official compose file. The
app's tracing wrapper does nothing when `LANGFUSE_ENABLED=false`. Langfuse Cloud is an
alternative, but only with the owner's approval, since it sends data to a third party.

*Implementation:* Langfuse server **v4** (4.46.0, the current major; same component
set as v3), with its own PostgreSQL (never the application's). Deviations from the official
compose file: no default secrets (`${VAR:-}` plus a `langfuse-config-check` one-shot service
that refuses to start the profile until every secret is set, because a `${VAR:?}` reference
would break `docker compose` for the default stack too), telemetry off, only the web UI
published and only on `127.0.0.1`, headless initialisation of the organisation, project, keys
and one user from `.env`. The tracing design is ADR-027.

## ADR-013: Authentication and authorization
**Status:** Accepted · implemented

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
- **Frontend** (implemented, ADR-029): the token is kept in memory plus `sessionStorage`, never
  `localStorage` or a URL, under a strict Content Security Policy. This trade-off is documented;
  httpOnly cookies with CSRF protection are the hardening path.

## ADR-014: React + TypeScript + Vite frontend, built in Docker, served by nginx
**Status:** Accepted · implemented (details in ADR-029)

A typed SPA that talks only to the documented API. It is built in a multi-stage Docker image
(Node for the build stage, nginx for serving), so no local Node install is needed.
*Alternative:* Streamlit (faster to build, but couples the UI to Python and doesn't show a real
client/API separation).

## ADR-015: AWS: single EC2 host running Compose, images from ECR
**Status:** Accepted for the private acceptance environment · implemented locally, not
provisioned (ADR-034)

See [aws.md](aws.md). It uses the same images, IAM role pattern, S3 and CloudWatch as an
ECS design, with far fewer moving parts and lower cost. The upgrade path to RDS, ElastiCache
and ECS Fargate is documented. Requires the owner's approval before any resource is created.

## ADR-016: GitHub Actions with OIDC
**Status:** Accepted · CI implemented; CD superseded by ADR-037 (no deployment workflow)

CI on every push and PR (lint, types, tests, image build). CD only on `main` after CI passes,
authenticating to AWS via OIDC. No AWS keys are stored in GitHub.

*Amendment (2026-11-30):* the CD half is superseded by ADR-037. The account's Free plan refuses
IAM OIDC providers, so no workflow can reach AWS without a stored key, which this record rules
out; the owner releases and deploys from the laptop instead. CI is unchanged.

*Implementation (CI):* `.github/workflows/ci.yml` runs the **same Compose containers and
commands** as `make check` instead of GitHub service containers, so CI and a laptop cannot
drift. Three parallel jobs: backend (Compose config, lint, format, mypy strict, the full suite
on PostgreSQL and the S3 emulator, `alembic check`, the offline evaluation), frontend (the
image's check stage, then the production image) and runtime images (backend, MLflow). The
stack gets throwaway credentials generated per run and masked; the LLM is the fake provider;
permissions are read-only; the only third-party action (`actions/checkout`) is pinned to a
commit. `terraform fmt`/`validate` joins it with the Terraform code.

## ADR-017: Terraform with S3 remote state
**Status:** Accepted · implemented and validated locally (fmt, validate, Trivy), not applied

A flat root module plus small modules only where they remove real duplication. Remote state in
S3 with native lockfile locking (`use_lockfile`, Terraform ≥ 1.10), so no DynamoDB table is needed.
No secrets in variables. Secret *values* are set out-of-band in SSM. `terraform validate`
runs in CI via the official container.

## ADR-018: Python dependency management with uv
**Status:** Accepted (approved by the owner) · implemented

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
**Status:** Accepted · implemented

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
  upcoming breakages during the backend foundation work: Starlette's test client moving from `httpx` to `httpx2`,
  and Alembic's `path_separator` deprecation.

## ADR-020: Arrow-native ingestion and profiling (no pandas in the upload path)
**Status:** Accepted · implemented

**Context.** The brief lists pandas for data work. Upload parsing and profiling must be typed,
memory-bounded and robust to messy files.

**Decision.** Parse CSV with `pyarrow.csv`, stream XLSX rows with openpyxl (read-only), and
compute the profile with `pyarrow.compute`. pandas is not used for ingestion or
profiling; it arrived later with scikit-learn (ML engine), where its API is the natural fit.

**Why.** Arrow gives explicit column types (no object-dtype ambiguity), a compact columnar
memory layout, and direct Parquet output with no conversion step. Its compute kernels
(`count_distinct`, `value_counts`, `quantile`, `min_max`, `group_by`) cover the profile. Verified
before adoption (pyarrow 25): a type change late in a multi-block CSV is re-inferred correctly;
duplicate or blank headers and a BOM are handled; ragged rows raise (and the message quoting
the row is not passed on).

**Consequences.** pyarrow ships no type hints, so it has a scoped mypy override and Arrow
values are `Any` at the boundary. One pitfall found and handled: Arrow infers `date32` for a
`date`/`datetime` mix and silently drops the time, so such columns are promoted to datetime first.

## ADR-021: Immutable dataset versions and failure-safe upload ordering
**Status:** Accepted · implemented

- **Immutability in the database.** A `BEFORE UPDATE` trigger on `dataset_versions` (migration
  `0003`) rejects changes to anything except the profiling fields. It applies to ORM and raw
  SQL alike, so no code path can rewrite the data an analysis or model was computed from.
- **Ordering.** Validate, parse and profile (no side effects), then write both objects to
  storage under a fresh version-id prefix, then lock the dataset row, assign the version number,
  insert and commit. On failure after the storage writes, the prefix is deleted
  (compensation). Deletes run in reverse order (rows, then objects). The worst case is an
  orphaned object, never a row pointing at missing data.
- **Profiling runs in the request** (bounded by the size and row limits). It could move to a
  background job; `profiling_status` already models `pending`, `completed` and `failed`.
- **Versioning** reuses the upload endpoint with a `dataset_id` form field. A version number is
  assigned under `SELECT … FOR UPDATE`, backed by a unique `(dataset_id, version_number)` constraint.

*Alternatives:* versioning by overwriting objects (loses reproducibility); a DB-first insert with
a "pending upload" status (needs a sweeper for abandoned rows); S3 object versioning alone
(not visible to the application model).

## ADR-022: Storage provisioning and request-size limits
**Status:** Accepted · implemented

- **Buckets are infrastructure.** Locally, a one-shot `storage-init` Compose service creates the
  bucket. On AWS, Terraform owns it, and the application's IAM role gets object-level
  permissions only (no `CreateBucket`). `init_bucket` refuses to run without a custom endpoint.
- **Body limits in middleware.** A pure ASGI middleware rejects bodies over the limit, either
  from the declared `Content-Length` or by counting streamed chunks, before FastAPI buffers the
  multipart body. That also caps what unauthenticated clients can make the server spool.
  FastAPI converts errors raised during body parsing into a 400, so the middleware suppresses
  the app's response and answers `413` itself.
- **Readiness** checks the database and the bucket (`HeadBucket`) independently and reports each.
  The number of S3 retries is configurable (`S3_MAX_ATTEMPTS`), which keeps probes fast.

## ADR-023: DuckDB sandbox and result-size policy
**Status:** Accepted · implemented

**Decision.**
- One fresh **in-memory** DuckDB connection per query. The dataset is **registered as an Arrow
  table**, loaded with only the referenced columns, so DuckDB needs no file access at all.
  External access, extension autoload/autoinstall and community/unsigned extensions are
  disabled, and the configuration is locked before the query runs.
- `temp_directory=''`: no spilling, so exceeding `ANALYSIS_MEMORY_LIMIT_MB` fails fast (0.2 s
  measured) instead of thrashing (about 28 s measured before this setting).
- Two independent statement checks: DuckDB's parser must see exactly one `SELECT`, **and** the
  text must start with `SELECT`/`WITH`. Found during testing: DuckDB reports a rewritten
  `PRAGMA version` as a SELECT, so either check alone is insufficient. The compiler never emits
  anything else. These checks are defence in depth.
- A watchdog thread calls `interrupt()` at `ANALYSIS_QUERY_TIMEOUT_SECONDS`.
- **Results are never silently cut:** without an explicit `limit`, more than
  `ANALYSIS_MAX_RESULT_ROWS` rows is `422 RESULT_TOO_LARGE`; with an explicit `limit` (top-N),
  the response says `truncated: true`. Only `row_limit + 1` rows are fetched in either case.

*Alternatives:* a view over `read_parquet(path)` with external access enabled only for that
path. Rejected, because the lazy view would need file access at query time, exactly what the
sandbox forbids. Materialising into PostgreSQL was rejected too (it would put large data in the
application DB, against ADR-005). A long-lived shared DuckDB process would give cross-user state
and a larger blast radius.

**Verified empirically (DuckDB 1.5.5)** before being relied on: Arrow registration works with
external access disabled; `COPY`, `ATTACH`, `INSTALL`, `LOAD`, `read_csv`, `read_text`, `glob`
and HTTP reads are all refused; re-enabling external access is refused; `lock_configuration`
blocks `SET memory_limit`/`threads`; `interrupt()` stops a runaway scan in 0.3 s. `CREATE TABLE`
*is* allowed in memory, which the statement checks block. Multi-statement strings execute
every statement, which the statement checks also block.

**Testing dependency.** Hypothesis (dev only) generates hostile column names and values for
property tests of the compiler/sandbox boundary.

## ADR-024: Agent-layer boundaries: planner seam, owner-bound tools, layered validation
**Status:** Accepted · implemented

**Decisions.**
1. **Planner protocol returns an `AnalysisPlan`.** The graph depends only on
   `Planner.create_plan(PlanningRequest) -> AnalysisPlan`. A catalog-based
   `DeterministicPlanner` that deliberately does not understand language (unknown questions
   are `UNSUPPORTED_REQUEST`) came first; the LLM planner was plugged in through
   `build_agent_components(settings)` without changing any node, route or tool.
2. **Tools are owner-bound and typed.** Tools are built per request with the authenticated
   user's id; their input models carry no identity, SQL, code, path or key fields. The
   execution tool accepts only an `AnalysisPlan` and delegates to `AnalysisEngine.run`. Static
   tests forbid the agent layer from importing DuckDB, pyarrow, storage, the compiler/executor
   or the DB layer.
3. **Validation at every boundary.** Planner output must be an `AnalysisPlan` instance
   (`PLAN_NOT_STRUCTURED` otherwise). The validator re-validates by round trip (defeating
   `model_construct` and mutation) and applies the engine's schema rules through
   `validate_plan`. The engine validates again independently, and DuckDB's sandbox is the last
   line. The executor refuses to run without a valid validation result, even if routing were broken.
4. **Bounded context.** `DatasetContext` is metadata plus at most 5 frequent values (≤ 50
   chars) per categorical column: enough for a planner to write filters, never rows.
5. **Failure semantics.** Each failure maps to one status: `planning_failed`,
   `validation_failed`, `execution_failed` or `failed` (not found, request, internal). A
   visualization failure is **non-fatal**, because the computed answer is still correct.
6. **No persistence yet.** The graph runs in-process without a checkpointer.
   `checkpoint_serializer()` derives an explicit deserialization allowlist from the state model
   tree for any future persistent, resumable runs (LangGraph warns that unregistered
   types will be blocked; the allowlist makes that explicit now).
7. **Repair loop bounded.** `AGENT_MAX_PLANNING_ATTEMPTS` (maximum 3). The deterministic planner
   needs 1 (it cannot repair a plan); the default is **2** for the LLM,
   which receives the previous plan and the validator's issues (ADR-025).

*Alternatives:* letting the LLM call the engine with SQL (rejected, ADR-007); passing the user
id through tool inputs (rejected: a model could change it); persisting state in PostgreSQL now
(deferred; background jobs later chose job-level retries instead of resumable graph state, ADR-028).

## ADR-025: LLM structured output, prompt isolation, grounded narrative and retry layering
**Status:** Accepted · implemented

**Context.** A model routes questions, write `AnalysisPlan`s and explain results.
Model output is untrusted in the same way as user input: it can be malformed, invented, or
steered by text hidden in the data (prompt injection).

**Decisions.**
1. **Three closed outputs.** `RouteDecision` (intent allowlist), `PlannerOutput` (an
   `AnalysisPlan` or a reasoned `cannot_plan`), `NarrativeOutput`. All strict and
   `extra="forbid"`; none has a field for SQL, code, paths, identities or secrets (tested). No
   tool calling: structured output is enough, so no application function is exposed.
2. **No second plan format.** The provider's constrained-decoding schema is derived from
   `AnalysisPlan` (recursion unrolled to the DSL's depth limit, unsupported keywords dropped).
   The strict Pydantic model, the schema-aware validator, the compiler and the DuckDB sandbox
   stay the security boundary; the derived schema only improves first-answer validity.
   `AnalysisPlan` is unchanged.
3. **Isolation of untrusted text.** Static, versioned system prompts; untrusted content only in
   allowlisted, JSON-encoded, `<>&`-escaped data blocks; explicit data-not-instructions rules.
   The model never sees ids, storage keys, credentials or rows beyond bounded profile values.
4. **Routing before data access**, on the question alone, mapped through the graph's own
   `ROUTES` table; anything that is not a valid decision fails closed.
5. **Bounded repair.** Unusable answers and invalid plans go back to the planner with the
   previous plan and structured issues while attempts remain
   (`AGENT_MAX_PLANNING_ATTEMPTS`, default 2, maximum 3), then `PLANNING_ATTEMPTS_EXHAUSTED`.
   `cannot_plan`, refusals and provider errors are not re-asked.
6. **Grounded narrative with a deterministic fallback.** The writer sees one facts payload; a
   lexical checker verifies numbers (with rounding tolerance), dates, category names and rejects
   causal/predictive/correlational/prescriptive claims against the same payload. One
   regeneration with the issues; then the fact-only narrative and a non-fatal warning. The
   answer never depends on the narrative.
7. **Retry layering.** Transient transport errors: SDK retries (`LLM_MAX_RETRIES` ≤ 3, backoff,
   `retry-after`). Bad answers: graph attempts. Grounding: one regeneration. Authentication and
   other 4xx: never. Worst case = `(1 + A + 2) × (1 + R)` requests, each bounded by
   `LLM_TIMEOUT_SECONDS`.
8. **Safe errors and logs.** SDK exceptions are mapped to fixed-message `LLMError` classes
   (`from None`); prompts, completions, questions and keys are never logged; SDK/HTTP loggers
   are pinned to WARNING. Per-call `LLMCallRecord` (provider, model, prompt version, attempt,
   status, latency, `usage{input, output, total}`) goes to the state, the API response and the
   logs, in the shape Langfuse uses (tracing sends the same records as generations).
9. **Provider specifics stay in providers.** No sampling parameters for Anthropic (current
   Claude models reject them; `LLM_TEMPERATURE` with `anthropic` fails at startup); effort is
   optional. OpenAI-compatible services get `max_tokens` and non-strict `json_schema` (or
   `json_object`) for the widest compatibility.

*Alternatives:* free-text answers parsed with regexes (rejected: unverifiable); letting the
model call tools that run queries (rejected: ADR-007); an LLM-as-judge grounding check (rejected
for now: non-deterministic, costs another call, and itself injectable; the lexical check is
conservative and testable); accepting the first narrative with a disclaimer (rejected: the
brief requires not trusting generated text).

*Limitations:* the grounding check is lexical and English-oriented (it cannot verify that a
correct number is attributed to the right category); provider-side limits on schema complexity
and request size are exercised only by real-provider runs (the real-model evaluation, ADR-033);
the synchronous endpoint held the
request for the whole LLM round trip (resolved by background jobs, ADR-028).

## ADR-026: ML engine: allowlisted scikit-learn pipelines, isolated training, pickle-free artifacts
**Status:** Accepted · implemented

**Context.** The ML engine adds supervised learning (classification, regression) to a system whose
rule is "the LLM plans, deterministic code computes". Training is CPU- and memory-heavy and
ran inside a synchronous API before background jobs (ADR-028); model files are executable in the
wrong format; model output (the plan) is untrusted.

**Decisions.**
1. **A second, closed DSL: `MLPlan` (`ml-plan-v1`).** Task, target and feature column names,
   model-family enum values, bounded split/preprocessing/metric options. No code, class names,
   hyperparameters or paths. Validated structurally (strict Pydantic) and against the
   version's schema/profile, in the graph (feeding the bounded LLM repair loop) and again in
   the service. `AnalysisPlan` is untouched: ML is a separate route, not a DSL extension.
2. **Allowlisted families with fixed hyperparameters.** Three per task (linear, random
   forest, histogram gradient boosting), chosen for being explainable, reliable and fast.
   `MODEL_REGISTRY` maps enum → class; nothing is looked up by name.
3. **Preprocessing inside the pipeline.** Impute/scale/one-hot are fitted by `Pipeline.fit`
   on the training split only (leakage prevention by construction), and the fitted pipeline
   is the artifact, so inference cannot diverge from training.
4. **Honest evaluation.** Seeded 70/15/15 split (stratified for classification), a baseline,
   selection on the validation split by a declared metric, the test split used once. Undefined
   metrics are `null` with a warning. Data checks have documented hard failures and warnings.
5. **Isolated training.** A process forked from a preloading `forkserver`, killed after
   `ML_TRAIN_TIMEOUT_SECONDS`, with `RLIMIT_DATA` = `ML_MAX_MEMORY_MB` (applied after native
   libraries load and thread pools are capped), no network/DB/storage access, errors
   reported as codes. Plus row, feature, candidate, category, matrix-size and model-size
   limits checked before or after training.
6. **Pickle-free, integrity-checked artifacts.** MLflow model format with skops
   serialisation; the file's SHA-256 is stored with the owner-scoped model row and verified
   before loading with an explicit allowlist of trusted types. No input example (it would
   copy dataset rows).
7. **Ownership in the application database.** `ml_models` (migration 0004, rows immutable by
   trigger) holds owner, dataset version, feature schema, metrics, evaluation, MLflow run
   id and artifact hash; every read is owner-scoped; MLflow never decides access.
8. **Same reporting path.** ML results become `ReportData(kind="ml")` with key metrics, so
   the LLM narrative writer, grounding check and fact-only fallback are reused (the
   check allows "predict..." wording for ML reports only).

*Alternatives:* LLM-written training code (rejected: arbitrary code execution); AutoML /
hyperparameter search (rejected for now: unbounded time, harder to explain); pickle or
joblib artifacts (rejected: loading executes code); cross-validation (deferred: multiplies
training time inside a synchronous request); Celery at that point (added later, ADR-028);
registering models in the MLflow registry (rejected: global names across tenants, ADR-011).

*Consequences:* deterministic, reproducible runs (same data + plan + seed = same model,
tested inline vs isolated); a hard ceiling on time and memory per training; the first
training after startup pays the forkserver start (~5–10 s).

---

## ADR-027: Workflow tracing: provider-neutral interface, metadata only, never fatal
**Status:** Accepted · implemented

*Context:* the LangGraph workflow, its LLM calls and its ML training need to be observable
(what ran, how long, which model and prompt version, how many tokens, which attempt failed
and why) without putting user data into a third system, without tracing becoming a way for a
request to fail, and without rewriting the graph.

*Decision:*

1. **Neutral interface, one adapter.** `Tracer` / `WorkflowTrace` protocols in
   `app/observability/base.py` with a no-op default; `LangfuseTracer` is the only module that
   imports the Langfuse SDK and only the factory imports it (architecture tests). Another
   backend (e.g. plain OpenTelemetry) would be a second adapter.
2. **Existing seams, not callbacks.** The workflow's `run` (one trace per `workflow_id`, the
   trace id derived from it), the existing node wrapper (node start/end through guarded
   helpers in `agents/observation.py`) and an `LLMCallListener` on the
   `LLMCallRecorder` (generations reuse `LLMCallRecord`). No LangChain/LangGraph callback
   handler, because those record node inputs and outputs.
3. **Metadata only, by construction.** The interface types carry identifiers only; an
   allowlist of keys with short, character-restricted scalar values; observation input/output
   are never set; the SDK `mask` as a second layer; only our spans exported through a private
   tracer provider. There is no "record content" switch.
4. **Never fatal.** Background export with a bounded timeout; every trace method guarded
   (first error logged once by type, then the trace is inert); a failing tracer, trace,
   listener or extraction helper cannot change a node's result; misconfiguration means no-op.
5. **Honest cost.** Token usage only; no cost is computed or sent by the application.
6. **Linking.** The trace carries `mlflow_run_id`, `mlflow_experiment_id` and `model_id`; the
   MLflow run carries `ada.workflow_id`, from which the trace id is derived.

*Alternatives:* Langfuse's LangChain `CallbackHandler` (rejected: records state content; ties
business code to callbacks); the `@observe` decorator on nodes (rejected: captures function
arguments and return values by default); capturing prompts and completions behind a flag
(rejected for now: the data-processing and access-control questions outweigh the debugging
gain; the node, attempt, codes and grounding outcome locate most problems); one trace per
LLM call (rejected: loses the workflow structure and the repair story).

*Consequences:* a trace shows the path, timings, attempts, token usage and failure reasons of a
workflow and links to its MLflow run, but not what the model said; tracing adds a background
exporter thread and at most `LANGFUSE_TIMEOUT_SECONDS` (plus SDK retries) at shutdown.

---

## ADR-028: Background jobs: durable state in PostgreSQL, Celery only executes
**Status:** Accepted

*Problem:* a question can take seconds to minutes (several LLM calls with repair, DuckDB
queries, model training in a separate process). Running it inside the HTTP request ties up an
API thread and the client connection, fails on client/proxy timeouts and loses the work when
the API restarts.

*Context:* the workflow (LangGraph), the engines and their limits already exist and must not be
duplicated; Langfuse traces are keyed by the workflow id, MLflow runs are tagged with it; every
resource is owner-scoped; Celery delivers at least once.

*Decision:*

1. **The job row is the source of truth.** A `jobs` table (migration 0005) holds identity,
   owner, pinned dataset version, status, workflow id, task id, retry count, cancellation flag,
   safe error code/message and references. The question and the outcome are JSON documents in
   object storage; no content, prompt, result or credential is stored in the row.
2. **Explicit state machine.** queued → running → succeeded/failed/cancelled, plus
   queued → cancelled/failed and running → queued (retry). Every change is a conditional
   UPDATE; a trigger enforces the same transitions, immutable ownership/identity and read-only
   finished jobs.
3. **Messages carry the job id only**, JSON-serialised. User input selects a closed `JobType`;
   a fixed table maps it to one of two registered tasks.
4. **Thin tasks, one runner.** The task parses the id and schedules retries; `JobRunner`
   claims the job, runs the existing `AnalysisWorkflow` with owner-bound tools and the job's
   workflow id, and records the outcome. Two small hooks in `WorkflowContext` (allowed routes
   per job type, a stop check before each node) are the only graph changes.
5. **Exactly-once effect on at-least-once delivery.** Only one conditional claim succeeds;
   other deliveries exit. Retries reuse the workflow id; an attempt that reached training is
   never retried; `ml_models.workflow_id` is unique.
6. **Bounded retries of transient failures only** (provider unavailable/rate-limited/timed
   out, storage or database briefly unreachable), with exponential backoff, at most
   `CELERY_TASK_MAX_RETRIES`.
7. **Enqueue after commit, off the request path, recovered by reconciliation.** The API
   commits, responds 202 and publishes in a background task. PostgreSQL-backed reconciliation
   (worker start, after each job, on API reads, CLI) publishes jobs that were never published,
   fails jobs that never started (queue timeout) or outlived their hard limit or worker.
8. **Threads pool; limits in the job layer.** Soft limit checked between nodes; hard limit
   enforced on the job state by reconciliation (the late result is discarded).
9. **Cooperative cancellation.** Queued: cancelled at once. Running: flagged, observed before
   the next node; a success recorded after the flag becomes `cancelled`.
10. **The synchronous workflow endpoint is removed.** `POST /datasets/{id}/jobs` is the only
    way to run the workflow over HTTP; `AnalysisWorkflow.run` stays the service-level entry
    point (tests, the runner).

*Alternatives:* keeping the synchronous endpoint next to jobs (rejected: two competing
execution paths); Celery's result backend as job state (rejected: not owner-scoped, expires,
no state machine); `autoretry_for` on broad exceptions (rejected: retries permanent failures
and multiplies SDK retries); a transactional outbox table plus a relay process (rejected as
more moving parts: the job row already is the outbox, and reconciliation is the relay);
Celery Beat for reconciliation (rejected: reads and worker events trigger it often enough, and
a CLI covers idle systems); prefork pool with daemon-flag workarounds (rejected: private
multiprocessing internals, verified to fail with the forkserver); publishing inside the request
(rejected after measuring ~16 s request latency with the broker down); passing the question in
the message (rejected: content in Redis and in broker logs); FastAPI `BackgroundTasks` for the
work itself (rejected: in-process, lost on restart).

*Consequences:* submission is fast and independent of broker health; a job is never left
`queued` or `running` silently; duplicate delivery is harmless; one workflow id links the job,
its Langfuse trace and its MLflow run. Costs: a worker process to run and monitor; results are
read by polling; cancellation and the soft limit act only between nodes (each node is bounded on
its own); the hard limit cannot kill a stuck thread, it only makes the job's state truthful;
the worker needs `PYTHONPATH=/app` so training processes can import the application.

*Failure/retry implications:* the total work per job is bounded by (1 + `CELERY_TASK_MAX_RETRIES`)
× the workflow's own bounds (planning attempts, narrative regeneration, provider retries,
query and training timeouts). A lost broker message is recovered from the database, a lost
worker is detected at restart or at the hard limit, a lost database write is detected at the
hard limit. Explicit-plan training (`POST /datasets/{id}/models`) remains synchronous and is
bounded by `ML_TRAIN_TIMEOUT_SECONDS`.

---

## ADR-029: Web UI: same-origin SPA, backend chart specs, cooperative job UX
**Status:** Accepted · implemented

*Context:* the platform needs a usable interface for the existing API (authentication,
datasets, background jobs, results, models) without new backend contracts, without putting
secrets or executable model output in the browser, and consistent with ADR-013 (token handling)
and ADR-014 (React, Vite, nginx).

*Decision:*

1. **Same origin.** nginx serves the static build and proxies `/api` to the API service, so the
   browser talks to one origin: no CORS configuration, no API URL in the bundle. The upstream
   is a start-up setting (`API_UPSTREAM`), resolved at request time.
2. **One typed API layer.** `src/api/types.ts` mirrors the backend contracts; all calls go
   through `src/api/client.ts` (fetch, JSON, the error envelope → `ApiError`) and
   `src/api/endpoints.ts`; uploads use XMLHttpRequest only for progress events. No state
   management library: React state, a small auth context and two hooks (`useAsync`,
   `useJobPolling`).
3. **Token (ADR-013).** Memory plus `sessionStorage`; a 401 or the token's expiry ends the
   session and returns to the login page. Enforced by a lint rule (no `localStorage`).
4. **Charts are data.** The backend's `VisualizationSpec` (six chart types, column names, sort,
   limit) is mapped to a fixed set of Recharts components; heatmaps render as a coloured table
   and histograms are binned for display only. Unknown types or columns degrade to a message,
   and an error boundary keeps a failing chart from taking the page down. Nothing from the
   backend or an LLM is executed or injected as HTML (lint rules forbid
   `dangerouslySetInnerHTML`, `eval` and `new Function`).
5. **Jobs as the backend defines them.** A question is submitted once (guarded against double
   clicks), then the job is polled (1.5 s, 5 s after 30 s, backoff on transient errors) until
   it is `succeeded`, `failed` or `cancelled`; polling stops at a terminal state and when the
   page is left. Cancelling a running job is shown as *requested* until the backend reports
   `cancelled` (cooperative cancellation, ADR-028). `503 JOB_RESULT_UNAVAILABLE` has its own
   message; raw bodies and internals are never shown.
6. **Strict headers.** CSP `default-src 'self'` with same-origin scripts, styles and requests
   only (no inline scripts, no eval), `frame-ancestors 'none'`, `nosniff`, `no-referrer`,
   a restrictive Permissions-Policy; nginx runs as a non-root user.
7. **Build = checks.** The Docker build runs format check, lint, typecheck and unit tests
   before building, so an image cannot be produced from failing code; a Playwright script
   (not part of the unit tests) drives the real UI against the running stack and fails on
   console errors or CSP violations.

*Alternatives:* serving the UI from FastAPI (couples deployments, weakens the header policy
for the API docs); calling the API cross-origin with CORS (more configuration and preflight
requests for no benefit); Redux or another state library (the state is per page and small);
a chart library that accepts HTML/JS templates or an LLM-generated chart (executable content);
server-sent events or WebSockets for job progress (polling the durable job row is simpler and
enough at this scale).

*Consequences:* the UI works with the API exactly as documented; a known contract gap is kept
rather than papered over: the job list carries no question text (the jobs table stores no
content), so history shows dataset, type, status and times, and the question appears on the
result page. The token remains readable by JavaScript in the tab (mitigated by the CSP; httpOnly
cookies are the hardening path).

---

## ADR-030: Abuse protection: shared counters in Redis, quotas in PostgreSQL, a per-user LLM limit
**Status:** Accepted · implemented

*Context:* a public deployment needs protection against password guessing, request floods on
expensive endpoints, unbounded storage and job use, and runaway language-model cost, without
new infrastructure and without making the API depend on an abuse aid for availability.

*Decision:*

1. **Fixed-window counters in the broker's Redis** (`INCR` + `EXPIRE NX` in one transaction,
   keys prefixed `ada:` and hashed, so no email or address is stored). One small interface
   (`CounterStore`) with an in-process implementation for tests and broker-less processes.
2. **Rate limits are route dependencies** after authentication: per user for uploads, job
   submission, queries, training and predictions; per client address for registration.
3. **Login throttle** counts failures per account+address, per account and per address, and
   is checked before the password hash; a success clears the account+address counter.
4. **Quotas are counted where the data is** (PostgreSQL): unfinished jobs per user, datasets per
   user, versions per dataset.
5. **Per-user daily LLM call limit** for real providers only: checked at job submission (API) and
   charged before every call by a provider wrapper in the worker (`UsageLimitedProvider`), so
   concurrent jobs cannot overshoot it and a refused call costs nothing. The counting lives in
   `app/services/llm_usage.py` because the API must never import the LLM layer.
6. **Failure modes:** rate limits fail open (the API stays up; the event is logged); the LLM
   limit fails closed (it protects money). *Amended (2026-10-22):* a call to Redis now waits
   0.25 s at most; while Redis is unreachable, rate limits and the login throttle count in each
   API process (weaker than shared counts: per process, from zero; bounded in memory), and the
   LLM limit fails closed after 1 s at most (docs/security.md, section 6).
7. **Client address:** `X-Forwarded-For` only from `API_TRUSTED_PROXIES`, right-most untrusted
   entry.

*Alternatives:* an API gateway or nginx `limit_req` (no per-user or per-account knowledge, and a
second place for policy); sliding-window or token-bucket counters (more state for little gain
at these limits); counting tokens or cost instead of calls (provider-specific pricing, and the
count is only known after the call); account lockout until reset (a denial-of-service lever).

*Consequences:* each limit is one setting, and `0` disables it; limits need no migration. An
attacker can lock one account out for up to 15 minutes with 20 failures (documented trade-off);
a fixed window can admit up to twice a limit across its boundary; behind a proxy,
`API_TRUSTED_PROXIES` must be set or all clients share one address.

---

## ADR-031: Evaluation: deterministic, three layers, a free scripted baseline
**Status:** Accepted · implemented

*Context:* unit tests prove the code; they do not show whether the system answers questions
correctly, plans them sensibly, or explains them truthfully. LLM-as-judge scores are noisy and
biased, and a real provider costs money, so neither can be the baseline.

*Decision:* an evaluation set (`backend/evals/cases.json`, validated on load) run through the
**real** workflow, compiler and DuckDB engine over a synthetic, seeded dataset
(`sample_data/student_performance.csv`), scored deterministically in three separate layers:
analytics (the answer equals ground truth computed independently from the CSV in plain Python),
plan (route, plan shape, stable failure codes, per-call error codes) and narrative (source and
grounding status, every number traceable to the answer, required mentions, forbidden claims).
The baseline scripts the model's answers with the fake provider, including failures a real model
cannot be asked to produce (malformed JSON, cut-off output, timeouts, rate limits, invented
numbers). The same cases run against the configured provider with `--mode configured --run-dir
<dir>` (paced, budgeted and resumable: ADR-033), which skips the injected-failure cases.

*Alternatives:* LLM-as-judge scoring (rejected as a gate: subjective, costly, non-deterministic);
golden narratives (brittle: any rewording fails); evaluating against the live API (needs the
whole stack and mixes persistence failures into answer quality).

*Consequences:* the baseline is free, fast and part of `make check`; it proves the pipeline
around the model, not a model's quality, until it is run with `--mode configured`. The dataset is
synthetic, so values are known by construction; ML training is outside the evaluation (routing
to ML is covered).

---

## ADR-032: Shares, growth and correlation as plan measures computed by the engine
**Status:** Accepted · implemented

*Context:* questions about shares ("what percentage of revenue is Electronics?"), differences
and growth between periods, and correlation could not be answered: the plan language had no
post-aggregation arithmetic, and the narrative may not compute numbers. Letting the model do the
arithmetic would break the core rule (the LLM plans, code computes).

*Decision:* two general building blocks instead of special cases: **conditional aggregation**
(an aggregation's own `filters`, compiled to `FILTER (WHERE ...)`) and **measures** computed after
aggregation from aggregation aliases only (`ratio`, `share_of_total`, `difference`,
`percent_change`); plus a **`correlation`** aggregate (Pearson, complete pairs) that always
reports its pair count. All of it compiles to parameterised DuckDB SQL with `NULLIF` guards.
Growth is relative to |baseline|; shares in a top-N are of the groups with a known key (the
missing-key rule); results mark percentages with `unit: "percent"`. Deterministic notes explain
null measures, negative baselines and weak correlations; correlation wording is allowed in a
narrative only when a correlation was computed, causal wording never.

*Alternatives:* free-form arithmetic expressions over aggregates (larger attack and validation
surface for little gain); window-function `LAG` for period-over-period trends (deferred: two
named periods cover the asked questions); letting the narrative compute shares (rejected:
ungroundable); Spearman or significance tests (out of scope; reported as unsupported).

*Consequences:* the same questions work through `POST /query` and the workflow; old plans and
stored results stay valid (all new fields are optional). The planner prompt grows by a few
hundred tokens. Period-over-period trends (`LAG`) remain a follow-up.

---

## ADR-033: Real-model evaluation on a free tier, `null` as "left out", the schema sent once
**Status:** Accepted · implemented

*Context:* the scripted baseline (ADR-031) proves the pipeline, not a model. A free API tier
(Groq: 8,000 tokens per minute, about 200,000 per day) cannot take the 29 real-model cases back
to back, and a rate limit or an outage says nothing about the model. Running the cases against
Groq `openai/gpt-oss-120b` then showed two costly mismatches between what a model sends and
what the application accepted.

*Decisions:*
1. **Paced, budgeted, resumable real-model runs** (`backend/evals/pacing.py`, `store.py`,
   `compare.py`). Every call waits for a request gap and for room in a 60-second token window, and
   is refused before it is sent when it would pass the daily budget (a ledger shared by all runs).
   Each finished case is appended to a run directory whose manifest (provider, model, prompt
   versions, case and data hashes, the settings that change answers) must match to resume. A case
   cut short by the provider or the budget is not scored (a transient failure runs once more); a
   request refused as too large for the tier is stored as not scored and the run goes on. Records
   keep the scores, call metadata (latency without the pacing wait), the summary, the validated
   plan and its SQL (without parameter values), and rejected planning attempts as field paths and
   rule codes only; never a prompt or the text of a rejected answer.
2. **`null` and "left out" mean the same in a model's answer** (`structured.absent_for_null`, the
   one exception to ADR-025's strict parsing): `null` in an optional list field takes its default
   (an empty list), and a left-out field that allows `null` is `null`. A wrong type, a `null`
   required list and a left-out field that does not allow `null` stay errors; plans sent to the
   API are not normalized. A third of the real model's first plans wrote `"having": null` for "no
   conditions", and each rejection cost a second planning call.
3. **The answer's JSON schema is sent once per request:** as the provider's structured-output
   schema (`json_schema`, `output_config`), or appended to the system message by the provider in
   plain JSON mode. Prompts no longer embed it (`planner-v5`, `ml-planner-v2`): the planner prompt
   had carried it too (73% of its text), which put planning requests at the free tier's
   per-request limit.

*Alternatives:* unpaced runs (rejected: rate limits would be scored as model failures); a paid
tier (not needed once paced); accepting more than `null` (rejected: that is guessing); keeping
the schema in the prompt and shortening the language guide instead (rejected: the duplicate was
the cause, and removing it cut a planning request from about 7,500 to about 4,300 tokens).

*Consequences:* a full run takes one to two days on the free tier and costs nothing; new prompt
versions or cases need a new run directory. Final run (`planner-v5`): 27 of 29 cases passed, none
refused, about 6,500 tokens per question (the first run passed 69% of the cases it could score);
results and known limitations in [testing.md](testing.md#real-model-results-groq-gpt-oss-120b-free-tier).
The planner prompt no longer states the field limits; the strict model still enforces them, at
the cost of a repair if a model exceeds one.

## ADR-034: The private acceptance environment: one instance, no inbound access
**Status:** Accepted · implemented locally (Terraform, compose, host scripts), not provisioned

*Context:* the 4 GiB size has to be measured on a real server before anything is public, on a
Free-plan account whose credits must not drain, with as few parts as one person can review.

*Decisions:*
1. **One `c7i-flex.large` in one region**: eu-central-1 at first, the account's project region
   eu-north-1 since ADR-037 (both configurable; another instance type only from
   an allowlist the owner edits), Amazon Linux 2023, one public subnet with no NAT gateway and no
   interface endpoints (billed by the hour); S3 through the free gateway endpoint.
2. **No inbound rule, no key pair, no public endpoint**: SSM Session Manager for shells and port
   forwarding; Run Command only through two documents with validated parameters. The TLS edge
   exists only as a compose profile for a later, separately approved phase.
3. **IMDSv2 with hop limit 2, and a host firewall rule** that lets only the compose app network
   (api, worker, mlflow, the backup job) reach the metadata service: the instance role is shared
   by those containers, not by the frontend, PostgreSQL or Redis.
4. **Least privilege written out**: the instance role gets datasets and MLflow prefixes, only
   `PutObject` on backups (with an explicit deny of everything else there), its own parameters
   and log groups, and a minimal SSM-agent policy instead of `AmazonSSMManagedInstanceCore`
   (which reads every parameter); both buckets accept it only through the VPC endpoint.
5. **Secrets only in Parameter Store** (SecureString, `aws/ssm`), created by the owner's script,
   read at boot into tmpfs; Terraform knows their names, never their values.
6. **The cost safeguards do not depend on the application**: the user data arms an 8-hour
   auto-stop (extendable to 24 h) and an expiry date before anything else; an alarm stops the
   instance after two idle hours; a $10 budget alerts (it does not cap); a read-only leftovers
   script lists what still costs after teardown.

*Alternatives:* ECS/Fargate with RDS and ElastiCache (more parts and cost than a measurement
needs); a NAT gateway or interface endpoints for private subnets (hourly cost); SSH with a
bastion (keys to manage, an open port); `AmazonSSMManagedInstanceCore` (broader than needed).

*Consequences:* reaching the application means an SSM tunnel; the instance's public IPv4 is
billed; the permissions are exercised only at the pre-flight, after provisioning
(docs/runbook.md). Trivy's findings that follow from the cost decisions are accepted in
`infrastructure/terraform/.trivyignore.yaml`, each with its reason and an expiry date.

*Amendment (2026-10-23, after an independent review):* (a) **The IMDS guard is the host's, not a
release's**: the user data installs it, and Docker's own unit applies it before every start of
the daemon (iptables `raw` table, by the app bridge's fixed name and subnet; fail closed), since
Docker restarts containers as it starts; a timer restores a missing rule; IMDSv2 token probes
from allowed and denied containers are part of `verify.sh`. (b) **The first deployment is its
own path** (`bootstrap.sh`): it establishes the secrets, the images, the database and the stack
itself and installs the release's units only after verification, instead of relying on units
only a deployed release has. (c) **Identities as the account has them**: the restore role trusts
IAM users with MFA or an Identity Center permission set's role (`restore_operator_identity`);
session ARNs are refused.

## ADR-035: Backups off the server: a bucket that can only grow
**Status:** Accepted · implemented locally, not provisioned

*Context:* a compromised server must not be able to read, replace or delete its own backups,
and a restore must not trust what the server says about them.

*Decisions:*
1. **A bucket of its own**, versioned, with Object Lock (GOVERNANCE; 1 day in acceptance, 14
   days planned for production) and expiry after 35 days.
2. **Conditional writes enforced by S3**, not by the client: the bucket policy denies a
   `PutObject` or `CompleteMultipartUpload` without `If-None-Match` to every principal (AWS's
   documented pattern); the uploader also sends it, and SHA-256 checksums that S3 verifies.
3. **Deletes, unlocks and protection changes** are denied to everyone but the named
   administrators; **reads** to everyone but a restore operator role that needs MFA.
4. **A backup counts only when restored**: dump, restore drill in a throwaway server, upload;
   a restore from S3 runs the drill again off the server and ignores the server's marker.
5. **Enforcement is proven on AWS before acceptance** (`backup_policy_check.py` as the
   instance role: 403, accepted, 412, then 403 for delete, read, list and retention).

*Alternatives:* the application's bucket with a prefix (one policy for two purposes); Object
Lock in COMPLIANCE mode for acceptance (no one could remove the bucket for the retention);
AWS Backup (another service and cost for one small database).

*Consequences:* copying objects into the backup bucket is impossible; a teardown waits for the
locks to expire or needs an administrator's bypass; a wrong administrator ARN locks everyone but
the account root out of those changes (documented).

*Amendment (2026-10-23):* the backups volume belongs to postgres (0750, files 0640), prepared by a
one-off service with CHOWN, FOWNER and DAC_READ_SEARCH only; the uploader reads through group 70;
the operator's drill copies a private download as root with four capabilities
(`verify-copy.sh`). After the lock expires, `scripts/aws/empty-backup-bucket.sh` empties the
bucket for teardown, never with the governance bypass; Terraform's `force_destroy` stays off (it
would bypass the lock).

## ADR-036: Releases: four immutable images, smoked before they are pushed, drained switches
**Status:** Accepted · implemented locally (workflow, scripts, tests), not yet run

*Context:* a deployment must be repeatable, reviewable and reversible on one host, without an
AWS key in GitHub and without two releases ever sharing Redis's admission state.

*Decisions:*
1. **A release is four images with one tag, `sha-<commit>`**: backend, frontend, MLflow and a host
   bundle (compose file, settings, scripts, units, the acceptance harness), all in ECR with
   immutable tags and scanned; a fixable CRITICAL vulnerability stops it (HIGH are assessed).
2. **The exact images are smoked before the push**: the production compose stack with an S3
   emulator, the API smokes, the browser smoke, backups and a restore.
3. **Manual, approved deployments only**: a `workflow_dispatch` in a GitHub environment with the
   owner as required reviewer; the deploy role trusts that environment only and may run one SSM
   document on the environment's instances. Terraform is never run by CI.
4. **`deploy.sh` switches drained**: a backup that succeeds right then, the old release's API and
   worker stopped, no admission lease left, admissions opened on the new Redis, migrations, the new
   release, verification; any failure rolls back to the running release. Migrations keep the
   previous release working (expand, then contract). Re-running a healthy release changes
   nothing; every script refuses to run outside a host marked as an ADA host, and has a dry run.

*Alternatives:* third-party deployment actions (more supply chain; the CLI on the runner
suffices); rolling or blue-green on one host (two releases sharing Redis, unsupported for
admission); pushing first and smoking on the server (a broken release would reach it).

*Consequences:* a deployment stops the API for the switch (about a minute; jobs are recovered by
reconciliation); the first deployment is a separate `initial` mode; the host keeps the
previous release's bundle and images for a rollback.

*Amendment (2026-10-23):* (a) **A release is its four image digests**, read from ECR (tags are
immutable) and recorded in the host's `release.env`; compose runs the images by digest; a retry
of a published release builds and pushes nothing; rollback, recover and status run from the host
alone. (b) **Two jobs, two roles**: a release job without a reviewer builds, pushes the missing
tags, then scans and smokes exactly the digests (findings in its summary), with a role that can
only push and read ECR; the deploy job waits for the owner's approval, with a role that can only
run the deploy document. (c) **Switches are locked first, journalled, always drained** (a way
back stops the partial new release before the old one starts), rollbacks never migrate, an
interrupted switch blocks everything until `recover` (also at boot), and the state is committed
last, in one rename.

*Amendment (2026-11-30, ADR-037):* decision 3's workflow, and amendment (b)'s two jobs and two
roles, are replaced by two scripts the owner runs from the laptop with their own short-lived
session: `release.ps1` (the release job's steps, unchanged: build if new, push the missing tags,
then scan and smoke exactly the digests) and `deploy.ps1` (the deploy document with the tag and
the digests read from ECR). The owner's reading of the scan before deploying is the approval.
The host side is unchanged.

## ADR-037: Releases and deployments from the owner's laptop (AWS Free plan)
**Status:** Accepted · implemented locally (scripts, operator container, tests), not yet run

*Context:* the account is a Free plan project in the new AWS sign-in experience, in eu-north-1
(Stockholm), with credits that expire. Its AWS-managed service control policy denies
`iam:*Provider*` (and IAM groups, console passwords, account aliases), so the GitHub OIDC provider
that ADR-016 and ADR-036 rely on cannot be created; AWS Support confirmed that only leaving the
plan's restrictions behind (irreversible, and without its spending limits) would lift it. The
CLI signs in with `aws login`: short-lived credentials (15 minutes, refreshed for up to 12 hours)
for the project's role, `role/managed/AccountFullAccessRole`, which the AWS SDK for Go v2, and so
Terraform's AWS provider, cannot read yet.

*Decisions:*
1. **No CI identity in AWS and no stored key.** The `shared` stack has no OIDC provider and no
   GitHub roles; the deployment workflow is removed. CI (ADR-016) is unchanged.
2. **The owner runs every AWS step from the laptop**, with their own `aws login` session:
   `scripts/aws/release.ps1` (build if new, scan, push the missing tags, then pull, scan and smoke
   exactly the digests), `scripts/aws/deploy.ps1` (the deploy document, then its outcome) and
   `scripts/aws/host.ps1` (start, stop, port forward, shell). Reading the scan before deploying is
   the approval the workflow's reviewer gave.
3. **Terraform and the POSIX scripts run in one pinned operator container**
   (`infrastructure/aws/ops.Dockerfile`: the AWS CLI 2.42.7 and Terraform 1.17.0, by digest;
   `scripts/aws/ops.ps1` on Windows). The laptop's `~/.aws` is mounted, so the container uses the
   same session; Terraform gets a `credential_process` profile that asks the AWS CLI for the
   session's current credentials whenever they run out, so a long apply never outlives them.
   Terraform's working data stays in a Docker volume, the state of `bootstrap` and the plans in
   the root's folder.
4. **The region is the project's, eu-north-1**, zone eu-north-1a (`c7i-flex.large` is offered
   and free-plan eligible there).
5. **The restore operator and the administrators are the sign-in's role**
   (`restore_operator_identity = "sign_in_role"`): the trust names the role, its path included,
   as `aws:PrincipalArn` sees it, like Identity Center's permission-set role; MFA is the
   sign-in's.
6. **The language model is a deployment setting, off by default**: `scripts/aws/set-llm.sh`
   stores the provider, model, URL and key in Parameter Store (Groq's `openai/gpt-oss-120b` by
   default, ADR-033); the host writes the key into a file only the worker reads. The smoke and
   the acceptance run keep the offline demo model.

*Alternatives:* activating the account's advanced features (lifts the deny, but irreversibly
and without the plan's spending limits); an IAM user's access keys in GitHub secrets (a
long-lived key, ruled out by ADR-016); running Terraform natively (an install on the laptop,
D5, and the same `aws login` limitation); a workflow that only builds (the release must be the
images that were scanned and smoked, by digest, so the push belongs with them).

*Consequences:* a release needs the owner's laptop, Docker Desktop and a session (up to 12
hours: `aws login` again); nothing deploys while the owner is away, which suits an
acceptance environment. The release, deployment and host logic are the same as ADR-036's.
Whether the container can use the laptop's session (`ops.ps1 check`) and Terraform's
`credential_process` are shown only with a real session; `ops.ps1 login` signs in inside the
container if the first cannot.
