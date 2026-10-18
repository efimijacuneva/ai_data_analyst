# Implementation Status

Legend: ✅ implemented and verified · 🟡 in progress · ⬜ not started · ⏸ waiting for owner approval

## Components

| Component | Status | Verification | Notes |
| --------- | ------ | ------------ | ----- |
| Project structure and documentation | ✅ | `.env` ignored, secret scan clean, doc links/anchors resolve, Mermaid diagrams render with mermaid-cli | Structure, docs, ADRs, `.env.example`. Git initialized by the owner |
| Backend foundation | ✅ | 41 tests at introduction (unit 20, API 15, integration 6), 98% branch coverage | FastAPI factory, settings, JSON logging + redaction, request IDs, error contract, SQLAlchemy + Alembic baseline, `/health` `/ready`, dev/runtime Dockerfile, Compose, Makefile + dev.ps1 |
| Authentication and authorization | ✅ | 108 tests at introduction, 99% branch coverage | `users` (migration 0002), Argon2id + rehash, JWT (pinned HS256, 8 required claims), register/login/me, `CurrentUser`, owner-scoping rule. 3 security issues found and fixed |
| Dataset management | ✅ | 290 tests at introduction, 98% branch coverage | SeaweedFS chosen after research (ADR-005); `datasets` + immutable `dataset_versions` (migration 0003 + trigger); upload validation and sniffing; Arrow ingestion to Parquet; profiling; owner-scoped endpoints with cross-user tests; failure compensation; sample data |
| Analytical engine | ✅ | +170 tests incl. 300 property-generated cases | AnalysisPlan DSL, schema-aware compiler (quoted identifiers, named params), sandboxed DuckDB over Arrow, result/time/memory limits, JSON-safe results, `POST /datasets/{id}/query`, smoke script |
| Agent workflow (LangGraph) | ✅ | +118 tests | Graph with pure routing and a bounded repair loop, typed state, Planner protocol + deterministic planner, owner-bound typed tools, layered validation, AnalysisEngine-only execution, VisualizationSpec, ReportData, architecture tests |
| LLM integration | ✅ | +231 tests, 98.6% branch coverage | LLMProvider (Anthropic, OpenAI-compatible, offline fake + demo responder), strict structured output, versioned prompts with delimited untrusted data, LLM intent routing (fail closed), bounded plan repair, grounded narrative with one regeneration and fact-only fallback, safe error mapping, bounded timeouts/retries, per-call usage records |
| ML engine and MLflow | ✅ | +319 tests, 99.0% branch coverage | MLPlan DSL + validation, deterministic preparation, allowlisted scikit-learn pipelines (preprocessing fitted on train only), seeded stratified 70/15/15 split, baseline + validation-based selection, single test evaluation, isolated training process (timeout kill, memory limit), MLflow server, skops artifacts with SHA-256 verification, owner-scoped `ml_models` (migration 0004), inference API, ML route, ML charts and grounded report |
| LLM/agent observability (Langfuse) | ✅ | +96 tests | Provider-neutral tracing interface with one Langfuse adapter; one trace per workflow; node and LLM observations; retry kinds; error categories; MLflow link; metadata only; never fatal; optional self-hosted profile. Evaluation scores and an evaluation set are not implemented |
| Background jobs (Redis + Celery) | ✅ | 1413 tests in the suite (unit 1106, API 206, integration 101), 99% branch coverage; ruff + mypy strict clean | Durable `jobs` table (migration 0005) with an explicit state machine, Redis broker, Celery worker (threads pool), job-id-only payloads, single-claim idempotency, bounded retries, cooperative cancellation, soft/hard limits, PostgreSQL-backed reconciliation, owner-scoped `/jobs` API replacing the synchronous workflow endpoint. See [jobs.md](jobs.md) |
| Frontend | ✅ | 60 unit tests (Vitest, in the image build with lint, typecheck and format check); browser smoke test passed against the running stack | React + TypeScript + Vite, served by nginx with a strict CSP and a same-origin `/api` proxy; authentication, datasets and upload with progress, questions as jobs with polling and cancellation, results with charts from backend specs, a Markdown report download, history, models and predictions (ADR-029). See [frontend/README.md](../frontend/README.md) |
| Hardening and evaluation | ✅ | 1553 backend tests (unit 1225, API 227, integration 101), 99% branch coverage; ruff + mypy strict clean; frontend 65 tests; evaluation 33/33 | Full security review; login throttle; per-user request budgets and quotas; per-user daily LLM call limit (real providers only); no-store headers; bounded offsets; evaluation framework with deterministic three-layer scoring ([security.md](security.md#6-rate-limits-and-quotas), [testing.md](testing.md#5-llm--agent-evaluation-framework), ADR-030, ADR-031) |
| AWS deployment | ⏸ | – | requires owner approval before any cloud action |
| CI/CD | 🟡 | CI: each job's commands run locally (backend gate, evaluation, frontend check, image builds); actionlint clean; first run on GitHub follows the owner's push | CI implemented (`.github/workflows/ci.yml`, ADR-016); CD (OIDC, ECR, deploy) not yet |
| Terraform | ⬜ | – | S3, ECR, IAM, EC2, CloudWatch, SSM |
| End-to-end acceptance | ⬜ | – | acceptance scenarios, checklist below |

## Acceptance checklist

- [x] Empty-folder initialization works (structure and docs created from an empty repo)
- [x] Git initialized (by the owner)
- [x] Backend starts
- [x] PostgreSQL works
- [x] Alembic migrations work
- [x] Authentication works
- [x] Authorization works (cross-user tests for datasets, jobs and models)
- [x] Dataset upload works
- [ ] S3 integration works (S3 API verified against SeaweedFS; AWS S3 itself not yet)
- [x] Dataset profiling works
- [x] DuckDB analytical execution works
- [x] Analysis API works (questions as background jobs: submit, status, result, cancel)
- [x] Background worker works (Redis + Celery, verified live incl. duplicate delivery, worker kill and broker outage)
- [x] LangGraph workflow works (LLM routing/planning/narrative; deterministic mode kept)
- [x] LLM provider abstraction works (fake verified live; Anthropic/OpenAI-compatible verified through their SDKs over a mocked transport; OpenAI-compatible verified live against Groq, `openai/gpt-oss-120b`: the real-model evaluation passed 27 of 29 cases, see [testing.md](testing.md#real-model-results-groq-gpt-oss-120b-free-tier))
- [x] ML pipeline works (classification + regression, verified live on the sample data)
- [x] MLflow tracking works (local server: runs, nested candidate runs, params, metrics, tags)
- [x] Model logging works (MLflow model format, skops, stored in the S3 emulator, reloaded and hash-verified)
- [x] Visualization works (backend chart specs rendered in the web UI; unsupported specs degrade to a message)
- [x] Reports work (report data and a grounded narrative per result; a finished result downloads as a Markdown report from the job page, built in the browser from the stored result, verified in a real browser; no PDF and no report endpoint)
- [x] Langfuse traces work (local self-hosted Langfuse 4.46.0: analysis and ML workflows traced, linked to MLflow, verified live)
- [x] Frontend works (verified in a real browser against the running stack)
- [ ] Unit tests pass (passing at the last run; final sign-off with the acceptance run)
- [ ] Integration tests pass (as above)
- [ ] API tests pass (as above)
- [ ] Docker Compose works (the local stack is verified: postgres, s3, redis, mlflow, migrate, storage-init, api, worker, frontend; final sign-off with the acceptance run)
- [ ] CI works (workflow added and verified locally job by job; confirmed by the first green run on GitHub)
- [x] Docker image builds
- [ ] ECR configuration works
- [ ] AWS deployment is documented
- [ ] Terraform validates
- [x] Security review completed (code-level review of backend and UI, 2026-09-28; cloud controls follow the deployment)
- [ ] Documentation complete
- [ ] End-to-end demo completed

## Change log

### Project initialization (2026-09-24)

- Inspected the directory: empty apart from an existing `.git` (branch `main`, no commits, `origin` set).
- Local tooling found: Python 3.10.11 (project targets 3.12), Docker 28.1 + Compose v2.35
  (daemon not running at the time), no Node.js, `make`, `uv` or Terraform. This led to ADR-002
  (Docker as the reference runtime).
- Created: backend package skeleton, top-level folders with README notes, `.gitignore`,
  `.gitattributes`, `.editorconfig`, `.env.example`, README and all docs with Mermaid diagrams.
- Decisions left open for the owner at the time: ADR-015 (AWS topology), ADR-018 (uv, since
  approved), the ADR-005 emulator image (since chosen).

### Backend foundation (2026-09-24)

- ADR-018 (uv) approved by the owner; ADR-019 records the foundation conventions.
- Dependencies are locked in `backend/uv.lock` (resolved in a container, so no host installs).
  Notable versions: FastAPI 0.141, SQLAlchemy 2.0.54, Alembic 1.20, psycopg 3.3, pydantic 2.13, pytest 9.1, mypy 2.3, ruff 0.16.
- Verified on the running stack: `/health` 200; `/ready` 200, then 503 with Postgres stopped
  (standard error format, `request_id` correlated in logs), then 200 again after restart;
  `/docs` and `/openapi.json` served; CORS preflight for `http://localhost:5173`; the app DB is
  at revision `0001`; the `_test` and `mlflow` databases exist.
- Runtime image verified: 209 MB, runs as non-root `app` (uid 10001), no dev tools or tests
  inside, starts with `APP_ENV=production`, Docker HEALTHCHECK healthy.
- Fixed (root causes, not workarounds): Starlette deprecated `httpx` for its test client, so we
  switched to `httpx2`; set Alembic `path_separator = os`; renamed `backend/alembic` to
  `backend/migrations` (it shadowed the installed package); 3 Mermaid syntax errors found by
  rendering.
- Local note: host port 8000 is used by another project on this machine, so the local `.env`
  sets `API_PORT=8001`.

### Authentication and authorization (2026-09-24)

- New dependencies: `pwdlib[argon2]` 0.3.1, `pyjwt` 2.15, `email-validator` 2.3.
- Migration `0002` creates `users` (UUID PK, unique lower-case email enforced by CHECK,
  Argon2id hash, `is_active`, timestamps).
- Endpoints: `POST /api/v1/auth/register` (201), `POST /api/v1/auth/login` (200),
  `GET /api/v1/auth/me` (200). All documented in OpenAPI with the bearer security scheme.
- Verified live: register 201, duplicate (different case) 409, weak password 422, wrong
  password 401 with `WWW-Authenticate: Bearer`, login returns a token with all 8 claims, `/me`
  200 with the token and 401 without or with a tampered one, stored hash `$argon2id$v=19$m=65536,t=3,p=4$`.
  No email, password, token or hash in the API logs.
- Found and fixed (all covered by regression tests):
  1. Settings validation errors echoed the offending value (for example a too-short JWT
     secret), so `hide_input_in_errors=True` was added.
  2. A concurrent duplicate registration hit the unique constraint during *flush* (outside the
     handler) and would have returned 500. It now returns 409.
  3. Database error text carried row values (email, hash): `hide_parameters=True`, plus
     scrubbing of PostgreSQL `DETAIL:` lines in log formatters.
- Test isolation changed to truncate-before-each-test (see testing.md) now that tables exist.

### Dataset management, storage, ingestion and profiling (2026-09-24/25)

- **Emulator research before implementation** (ADR-005): MinIO community archived (Apr 2026),
  LocalStack needs an account token (since 2026.03), RustFS still alpha, Garage AGPL with manual
  setup. **SeaweedFS 4.47** chosen, and a throwaway spike verified the S3 operations we need,
  multipart, presigned GET, rejection of wrong secrets, and anonymous 403.
- New dependencies: boto3 1.43, pyarrow 25.0.1, openpyxl 3.1.5, defusedxml 0.7.1,
  python-multipart 0.0.32; dev: boto3-stubs[s3], types-openpyxl.
- Migration `0003`: `datasets`, `dataset_versions` (7 check constraints, unique
  `(dataset_id, version_number)`, cascading FKs, `(owner_id, created_at)` index) and the
  immutability trigger.
- Compose: `s3` (SeaweedFS, credentials mandatory, healthcheck `/healthz`) and the one-shot
  `storage-init`. `.env` got locally generated emulator credentials (not printed).
- Verified live (smoke test through the API): the 3 sample files uploaded and profiled
  (duplicates, ID/date/target columns detected); an XLSX version 2 on a CSV dataset; the intruder
  got 404 on every endpoint (owner data intact); PNG/Latin-1/ragged/header-only/.exe/fake-xlsx
  uploads rejected with the right codes; the traversal filename stored as `passwd.csv` only;
  52 MB gave 413; objects under `datasets/{id}/versions/{vid}/original/source.*` and `data.parquet`;
  anonymous S3 GET 403; delete removed all objects. No cell values, emails, passwords or tokens
  in the API logs.
- Found and fixed: see the dataset management review in [security.md](security.md). Also
  `created` is a reserved `LogRecord` attribute (bucket-init crash), and S3 retries made
  readiness slow when storage is down (now `S3_MAX_ATTEMPTS`). The authentication curl example
  in api.md had lost its line continuations (fixed).

### Analytical engine (2026-09-25)

- New dependencies: `duckdb` 1.5.5 (runtime) and `hypothesis` 6.168.1 (dev, property tests).
  No new migration; the engine runs over the immutable dataset versions.
- The sandbox behaviour was verified empirically before design (ADR-023): Arrow registration
  with external access disabled; file, network, extension, `COPY` and `ATTACH` refusal;
  configuration lock; interrupt. It showed that multi-statement strings run every statement and
  that `CREATE TABLE` is allowed in memory, which led to the single-SELECT check.
- Found during testing and fixed: DuckDB parses `PRAGMA version` as a SELECT (added a prefix
  check); memory-cap failure took ~28 s due to spilling (now `temp_directory=''`, ~0.2 s);
  dead code removed after the coverage review.
- Verified live with `scripts/smoke_analysis_engine.py`: revenue by category (Electronics
  first, 6 rows, SQL shown), 12 monthly rows for 2024, 6 rejected plans with correct codes, the
  injected value matched 0 rows, and the intruder got 404. The API logs held no values, tokens
  or passwords; `columns_loaded: 1` confirms column pruning.

### Agent workflow (LangGraph) (2026-09-25)

- New dependency: `langgraph` 1.2.12. Its transitive dependencies include `langchain-core`
  1.6 and the `langsmith` client (tracing pinned off). The resolver also moved `websockets`
  17.1 → 16.1.1 (a uvicorn extra) to satisfy LangGraph.
- LangGraph was probed before design: Pydantic state and typed runtime context work; a raw
  dict input with unknown keys is accepted silently (so the workflow always validates state
  itself); checkpoint deserialization needs a type allowlist (added `checkpoint_serializer()`).
- Planner seam and tools as in ADR-024; `validate_plan` added to the analysis service so the
  validator reuses the engine's rules (no duplication).
- Verified live with `scripts/smoke_agent_workflow.py` (no LLM key): revenue by category (plan,
  result, bar spec, key metrics, SQL provenance), a 24-month line chart, an unsupported
  question, a validator rejection that never reached the executor, and the intruder's 404.
- An engine message fix found by the smoke test: an aggregate sort error could end with
  "Available: ." when every output was invalid; it now says so explicitly.

### LLM provider integration, structured planning, grounded reasoning (2026-09-25)

- New dependencies: `anthropic` 1.8.0 and `openai` 3.19.2 (official SDKs; both use `httpx2`)
  plus two small transitive packages (`jiter`, `docstring-parser`). No migration.
- SDK behaviour probed before design: Anthropic 1.x `messages.create` has no sampling
  parameters and takes structured output via `output_config.format`; both SDKs retry only
  connection errors, 408/409/429 and 5xx (503 with `max_retries=2` → 3 requests, 401 → 1),
  honour `retry-after-ms`, and can be driven offline with `httpx2.MockTransport`.
- Found and fixed (all with tests): the schema deriver initially detected only
  self-recursion and emitted `null` for a recursive field without an alternative; a truncated
  answer gave the repair prompt no feedback; the "no secret-named state field" rule and the log
  redaction (keys containing "token") conflicted with token-usage fields, resolved by
  Langfuse's `usage{input, output, total}` shape instead of weakening either rule.
- Verified live (`LLM_PROVIDER=fake`, no key): `smoke_agent_workflow.py` all checks passed;
  `smoke_llm_workflow.py` exits 2 without a real provider, 1 for a question the demo model
  cannot answer, 0 with `--allow-fake` on a demo question. Logs held only call metadata.
- Runtime image 537 MB, uid 10001; `LLM_PROVIDER=anthropic` without a key fails at startup
  with `requires LLM_API_KEY`.
- **Owner's opt-in:** a call to a real provider. Put `LLM_PROVIDER`, `LLM_MODEL` and
  `LLM_API_KEY` in the local `.env` and run `scripts/smoke_llm_workflow.py`.
- **Local `.env` note:** an earlier `.env.example` suggested `AGENT_PLANNER=deterministic` and
  `AGENT_MAX_PLANNING_ATTEMPTS=1`. If your `.env` still has them, the LLM path stays off; the
  defaults are `llm` and `2`.

### ML engine, training, evaluation and MLflow (2026-09-26)

- New dependencies: `scikit-learn` 1.9.1, `mlflow-skinny` 3.16.1, `pandas` 3.0.6, `skops`
  0.16.0 (runtime); `pandas-stubs` (dev). Transitive: numpy 2.5.3, scipy 1.18.1, joblib,
  threadpoolctl, cloudpickle, and MLflow's client dependencies. No existing package version changed.
- Migration `0004`: `ml_models` (owner, dataset, version, feature schema, metrics, evaluation,
  MLflow run id, artifact SHA-256), rows immutable by trigger.
- Compose: `mlflow` service (official `ghcr.io/mlflow/mlflow:v3.16.1` + pinned psycopg2-binary
  2.9.13 and boto3 1.43.102, non-root), backend store = the `mlflow` Postgres database,
  artifacts = `s3://$AWS_S3_BUCKET/mlflow/` in SeaweedFS, proxied by the server; UI on
  `127.0.0.1:${MLFLOW_PORT:-5000}`.
- Probed before design: `mlflow-skinny` works against a SQLite store (the file store is refused
  by 3.16); `save_model` shells out to `uv export` unless requirements are explicit; skops needs
  an explicit trusted-types list; `RLIMIT_DATA` must follow the loading of native libraries;
  sklearn reports undefined metrics with warnings; pandas 3 returns `StringDtype` for Arrow strings.
- Found and fixed: OpenBLAS thread start-up failing under the memory limit on a 20-CPU host
  (thread pools capped before the limit); joblib/loky refusing parallelism in the daemonic
  training process (threading backend); `after_orchestrator` still hard-coded the analysis
  route (caught by a test); a PyJWT typing change triggered by the new `cryptography`
  dependency; MLflow's default-on usage telemetry (disabled in both images).
- Verified live: `smoke_ml_workflow.py` all checks passed (classifier and regressor trained in
  the isolated process in ~13 s with three candidates; deterministic predictions; the ML route;
  rejections). MLflow REST showed parent runs with nested candidate runs, the `ada.*` lineage
  tags and `model.skops` artifacts in SeaweedFS. Logs held no feature values, predictions,
  tokens or questions. Runtime image 946 MB.

### LLM/agent observability with Langfuse (2026-09-26)

- New dependency: `langfuse` 4.15.6 (the OpenTelemetry-based SDK). Transitive: the OTLP/HTTP
  exporter packages 1.45.0, googleapis-common-protos, backoff, wrapt. No migration (the trace id
  is derived from the workflow id).
- Code: `app/observability/` (interface and no-op, redaction, error categories, Langfuse
  adapter, factory), `app/agents/observation.py` (guarded helpers). Wired through existing
  seams only; graph topology and business logic unchanged.
- Compose: optional `observability` profile (`langfuse-web`, `langfuse-worker` 4.46.0,
  ClickHouse 25.12, Redis 7.4, digest-pinned MinIO, own Postgres 17, `langfuse-config-check`);
  telemetry off; only the UI published, on `127.0.0.1:${LANGFUSE_PORT:-3000}`.
- Probed before design: `start_observation(as_type="event")` opens a separate trace (so events
  use `create_event`); float metadata arrives as strings; clients with the same public key
  share one pipeline; server v4 runs "events-only"; `${VAR:?}` in Compose breaks every profile.
- Found and fixed: a non-fatal node error code overwritten on span end; an unguarded tracer
  shutdown; `service.name` reported as `unknown_service`.
- Verified live with throwaway keys (since removed): smoke scripts passed with tracing on; the
  ML trace had the expected hierarchy and its `mlflow_run_id` resolved to the MLflow run whose
  `ada.workflow_id` equals the trace's workflow id. No content in stored observations or logs.

### Background jobs with Redis and Celery (2026-09-26/27)

- New dependencies: `celery[redis]` 5.6.3 (kombu 5.6.2, redis-py 6.4.0, billiard, vine, amqp);
  dev: `celery-types`. No existing package version changed.
- Migration `0005`: `jobs` (state machine, trigger for transitions and immutable identity,
  check constraints, indexes) and a partial unique index on `ml_models.workflow_id`.
- Compose: `redis` (no published port, append-only persistence) and `worker` (same image,
  non-root, healthy on a Celery control ping). The API no longer builds an LLM provider or a
  tracer; workers do.
- The synchronous `POST /datasets/{id}/workflow` endpoint was replaced by `POST
  /datasets/{id}/jobs` with `/jobs` status, result and cancel endpoints (ADR-028).
- Probed before design: prefork pool children are daemonic and cannot start the ML training
  process (also not with a reset daemon flag), so the worker uses the threads pool and the job
  layer enforces the time limits.
- Found and fixed: the `ml` queue bound to the `analysis` exchange; Celery's CLI hiding
  application logs; training processes unable to import the application under the Celery CLI
  (`PYTHONPATH=/app`); publishing inside the request blocking ~16 s with the broker down
  (publishing now happens after the response). In the pre-commit review: the retry budget used
  the message's own counter, so a republished message could restart it (the persisted
  `retry_count` is now authoritative); a corrupt stored result gave a generic 500 (now
  `503 JOB_RESULT_UNAVAILABLE`).
- Verified live: see [jobs.md](jobs.md#14-verification) (queueing, cancellation, duplicate
  delivery, worker `SIGKILL`, Redis outage, runtime image as a worker).

### Web frontend (2026-09-28)

- New `frontend/`: React 19 + TypeScript (strict) + Vite, React Router, Recharts; Vitest,
  Testing Library, ESLint, Prettier. No state-management, HTTP or UI-kit libraries. All Node
  tooling runs in Docker.
- Image: build stages run `npm ci`, then format check, lint, typecheck and the unit tests, then
  the production build; the runtime is `nginx-unprivileged` (uid 101) with a strict CSP and
  security headers, SPA routing and a same-origin `/api` proxy (`API_UPSTREAM`).
- Compose: `frontend` service on `127.0.0.1:${FRONTEND_PORT:-5173}`, after a healthy API;
  `make frontend-check` / `.\scripts\dev.ps1 frontend-check`, included in `check`.
- No backend change. Documented contract gap: the job list does not carry the question text
  (the jobs table stores no content), so the history shows dataset, type, status and times.
- Found and fixed while testing in the browser: a long key-number value overflowing its card;
  feature importance labelled as the test split (it is computed on the validation split).
- Verified live: headers and deep links through nginx, the `/api` proxy, and a Playwright run
  of the full flow (register, upload, analysis and prediction jobs, prediction, cancellation,
  history, logout) with no page error, console error or CSP violation (ADR-029).

### Answer rules and readable narratives (2026-09-28)

Two issues found while testing the web UI with a real LLM (Groq, `openai/gpt-oss-120b`):

- **Wrong answer:** "Which region has the highest average order value?" answered with the
  *missing* region: 66 sales rows have no region and, as a group, the highest average. The
  plan and SQL were literally correct; the answer was not. A valid plan from a question now
  passes a deterministic rule (`backend/app/agents/plan_rules.py`, run by `analysis_validator`):
  grouped plans with a `limit` get an `is_not_null` filter on their group keys, visible in the
  validated plan and SQL, with a warning on the result. Breakdowns without a limit and the
  engine endpoint (`POST /datasets/{id}/query`) are unchanged. The planner prompt asks for the
  same filter (`planner-v2`).
- **Unreadable numbers:** narratives quoted averages such as `44.11631944444444`. The writer's
  facts are tidied to six significant digits (never fewer than two decimals) and the report
  prompts ask for rounding (`report-v2`, `ml-report-v2`); the grounding check already accepts
  correctly rounded numbers. Stored results and key metrics keep full precision.
- Groq documented as a no-download provider option (`.env.example`, [agents.md](agents.md)).
- Verified: 1444 backend tests (+31), 99% branch coverage, ruff and mypy strict clean; frontend
  60 tests. All automated tests use the offline fake provider; a live check against a real LLM
  is pending the owner's approval.

### Unusable model answers (2026-09-28)

Found in a live run with Groq: the planner wrote the missing-group filter itself, so no note
was shown; and a summary with the wrong structure was labelled `INVALID_ANALYSIS_PLAN`, not
asked again, left no trace of what was wrong, and was reported as "could not be verified".

- The missing-group note describes the plan that runs, whoever wrote the `is_not_null` filter
  (`missing_group_note` in `plan_rules.py`).
- Structure errors of any task have one code, `LLM_SCHEMA_MISMATCH`, with task-specific wording
  (routing decision, analysis plan, ML plan, summary); `INVALID_ANALYSIS_PLAN` again means only
  a well-formed plan that breaks the dataset's rules. UI failure title and telemetry category
  (`malformed_output`) added.
- The summary gets one regeneration for an unusable answer (wrong structure, invalid JSON, too
  long), as for an ungrounded one, with the issues in a new `<structure_feedback>` block.
- `ReportNarrative.rejected_output_issues` records `{attempt, path, code}` only: expected field
  names and list positions (invented keys become `*`), plain validation codes; no content.
- The fallback warning names the actual cause (structure, invalid JSON, length, grounding,
  refusal, timeout, rate limit).
- Verified: 1476 backend tests (+32), 99% branch coverage, ruff and mypy strict clean; frontend
  61 tests. Offline fake provider only; no live LLM check yet.

### Hardening and evaluation (2026-09-28)

- **Security review** of the backend and UI (log in [security.md](security.md#hardening-review-2026-09-28)).
  Fixed: no brute-force or flood protection; no per-user limits or quotas on expensive
  operations; possible runaway LLM cost; list `offset` past 2^63 answered 500 (PostgreSQL
  `bigint out of range`); API responses (including the login token) had no `Cache-Control`.
- **Abuse protection** (ADR-030): fixed-window counters in the broker's Redis (`app/core/counters.py`,
  in-process without a broker); login throttle checked before the password hash; per-user
  budgets for uploads, job submission, queries, training and predictions; registration per
  client address (`X-Forwarded-For` only from `API_TRUSTED_PROXIES`); quotas for unfinished
  jobs, datasets and versions; `Cache-Control: no-store` middleware. The UI shows each 429's
  message and wait time.
- **Per-user daily LLM limit** (`LLM_DAILY_CALL_LIMIT_PER_USER`, default 200 calls): checked at
  job submission and charged before every real-provider call in the worker; never applied to
  the fake provider; fails closed (`LLM_USAGE_UNAVAILABLE`, retried).
- **Evaluation** (ADR-031): `backend/evals/` with 33 cases in 15 categories over a synthetic,
  seeded `sample_data/student_performance.csv`; the real workflow and engine; deterministic
  scoring of analytics (independent ground truth), plan and narrative; text and JSON reports;
  `make eval`, part of `make check`; `--mode configured` for a real provider (not run).
- 16 new settings (Compose and `.env.example`, no secrets); no migration; no new dependency.
- Cleanup: two leftover numbered-stage labels in `scripts/smoke_analysis_engine.py` test emails.
- Verified: 1553 backend tests, 99% branch coverage, ruff and mypy strict clean (now including
  `evals/`); frontend 65 tests; evaluation 33/33; `alembic check` clean; Compose valid for the
  default stack and the observability profile. Offline fake provider only; no live LLM check.

### Cleanup and CI (2026-10-06)

Follow-ups from the read-only project audit (2026-10-06):

- **LLM key only in the worker.** `docker-compose.yml` passed `LLM_API_KEY` and the Langfuse
  keys to every backend container, and settings validation required the key in every process,
  so the API needed a key it never uses. Now only the worker receives them; settings validate
  the non-secret LLM settings, and the provider factory requires the key where a provider is
  built (worker startup: a worker without the key still refuses to start). The configured
  evaluation runs in the worker (`docker compose run --rm worker python -m evals --mode
  configured`), which now mounts the sample data read-only.
- **Architecture diagram** corrected: the real workflow steps (only router, planner, ML planner
  and narrative call the model), profiling at upload, what S3 really stores.
- Removed the empty `app/services/reports/` placeholder (reports are built in
  `app/agents/report.py`).
- `API_DOCS_ENABLED`: Swagger UI, ReDoc and `/openapi.json` are off with `APP_ENV=production`
  unless enabled.
- `scripts/dev.ps1` normalised to CRLF, as `.gitattributes` requires.
- **CI** (`.github/workflows/ci.yml`): backend (Compose config, lint, format, mypy strict, the
  full suite, `alembic check`, evaluation), frontend (check stage, nginx image) and runtime
  images (backend, MLflow); throwaway per-run credentials, read-only permissions, no secrets,
  `actions/checkout` pinned to a commit. CI badge in the README.- Verified locally: 1560 backend tests (unit 1227, API 232, integration 101), 99% branch
  coverage, ruff and mypy strict clean, `alembic check` clean, evaluation 33/33; frontend check
  stage and all three images build; Compose valid without a `.env` (CI-style variables) for both
  profiles; actionlint clean; on the running stack the API has no `LLM_API_KEY` and the worker
  has it. The first CI run on GitHub follows the owner's push.

### Shares, differences, growth and correlation (2026-10-07)

- **Engine** (ADR-032): conditional aggregation (an aggregation's own `filters`, compiled to
  `FILTER (WHERE ...)`), post-aggregation **measures** from aggregation aliases only (`ratio`,
  `share_of_total`, `difference`, `percent_change`; `NULLIF` guards; growth relative to
  |baseline|), and a `correlation` aggregate (Pearson over complete pairs, with an automatic
  `<alias>_pairs` count). Validation for every rule; percentages carry `unit: "percent"`.
- **Agent layer:** deterministic labels, a correlation strength scale, notes for null measures,
  negative baselines, shares over known groups and thin or undefined correlations; charts plot
  the measure; grounding allows "correlation" wording only when one was computed (causal
  wording never); prompts router-v3, planner-v3, report-v3; four new demo questions.
- **UI:** percentages shown with a % sign (two decimals) in the result table and key numbers.
- **Evaluation:** 43 cases (was 33) in 19 categories; the ground truth computes the new
  measures and correlations independently; a case may use another sample file (`sales.csv` for
  dated growth). The former "correlation is unsupported" case now expects a computed
  correlation; a p-value question is the new unsupported case.
- **Found and fixed:** the fact-only summary writer crashed on a key metric with no value (the
  facts omit nulls), which would have failed any job whose overall aggregate matched no rows,
  including the summary fallback with a real model. Found by the new missing-baseline
  evaluation case; regression test added.
- Verified: 1652 backend tests (unit 1313, API 238, integration 101), 99% branch coverage, ruff
  and mypy strict clean, `alembic check` clean; frontend 66 tests (also in the image's check
  stage); evaluation 43/43; actionlint clean; doc links clean. Fake provider only.

### Paced real-model evaluation (2026-10-08)

- **Why:** a free API tier (Groq: about 8,000 tokens per minute, 200,000 per day) cannot take
  the 29 real-model cases back to back (about 81 calls, ~240,000 tokens), and the configured run
  kept nothing until the end, counted rate limits as model failures and reported no tokens.
- **Pacing and budget** (`backend/evals/pacing.py`): every call waits for a request gap (20 per
  minute) and for room in a 60 s token window (7,000), and is refused before it is sent if it
  would pass the daily budget (150,000 tokens per UTC day); a case starts only with 20,000 left.
  Tokens are recorded after every call in a ledger shared by every run (`eval-runs/usage.json`).
- **Resumable runs** (`backend/evals/store.py`): one line per finished case in
  `eval-runs/<run>/results.jsonl` (scores, calls, tokens, latency, the final summary; no prompt),
  a manifest that refuses a different model, prompts, cases, data or settings. A case cut short
  by the provider or the budget is not scored; transient failures run once more after a pause.
- **Command line:** `--mode configured` requires `--run-dir`; new `--only`, `--category`,
  `--max-cases`, `--rpm`, `--tpm-budget`, `--daily-token-budget`, `--case-reserve`, `--dry-run`.
  The offline run is unchanged. `python -m evals.compare <run-dir>` compares a run with the
  offline baseline by category and layer, with tokens and latency per task.
- `eval-runs/` ignored by git and by the backend image build. The sample-data README and a test
  comment now give the real 2024 → 2025 revenue growth, 12.14% (they said ~15%).
- Verified offline only (no real model called): 1688 backend tests (unit 1349, API 238,
  integration 101), 99% branch coverage, ruff and mypy strict clean, `alembic check` clean,
  evaluation 43/43; doc links clean. The first real-model run is the owner's next step.

### Real-model findings: correlation check and Groq JSON refusals (2026-10-09/10)

- **Correlation false negative** (found by the Groq smoke run): the evaluator matched a
  correlation by its first column only, so a correct plan with the two columns in the other
  order failed the plan layer. A correlation now matches in either order; the second column is
  still required (`relevant_columns`) and checked by the analytics layer.
- **Groq JSON refusals** (found by the full run): Groq rejects an answer that is not valid JSON
  for the requested format with HTTP 400 `json_validate_failed` instead of returning it. That was
  mapped to `LLM_REQUEST_FAILED`, which failed the job (and stopped the evaluation) without the
  repair a malformed answer gets. It is now `LLM_MALFORMED_OUTPUT`: the planner re-plans, the
  summary is regenerated. The rejected text in the error body is never read.
- **Diagnosis:** a request an OpenAI-compatible service refuses keeps its HTTP status and short
  error code (identifier-like codes only), logged as `llm_request_rejected` and shown by the
  evaluation's progress output; never the service's message.
- Verified offline only: 1701 backend tests (unit 1362, API 238, integration 101), 99% branch
  coverage, ruff and mypy strict clean, evaluation 43/43.
- **Requests too large for Groq's free tier** (found by the full run): Groq refuses a request
  larger than its whole 8,000-token per-minute limit with HTTP 413 (`rate_limit_exceeded`). A
  planning request is about 7,300 tokens, so a second planning attempt can exceed it; waiting
  cannot help. The evaluation now stores such a case as not scored (`outcome: too_large`), lists
  it apart and goes on with the next case; resuming skips it. Records written earlier still load.
- Checked offline: ruff and mypy strict clean, evaluation 43/43, the evaluation and provider
  tests pass. Full suite: 1708 tests, **1707 passed, 1 failed**: the Hypothesis property test
  `test_grouping_by_hostile_column_matches_a_counter` generated a column named `N`, which
  collides with the test's own count alias `n` (DuckDB names are case-insensitive), and the
  compiler correctly rejects the plan (`duplicate_name`). The test predates that rule and never
  drew such a name before; it is unrelated to this change and its fix awaits the owner's approval.

### Real-model run results and evaluation diagnostics (2026-10-11)

- **The full Groq run** (gpt-oss-120b, 29 cases a real model can run): 18 passed, 8 failed, 3 not
  scored (too large for the free tier); 90 calls, 320,435 tokens over three days. An
  investigation classified the failures: the evaluation too strict (conditional counts, a
  comparison's filter and wording, an out-of-date relationship question), prompt gaps (missing
  groups in plain breakdowns; causal words in summaries the safety check rejects), and one plan
  the model never got into the required structure. A third of the first plans had the wrong
  structure; why could not be told from the records.
- **Plan check:** in a plan without groups, a filter inside a `count` aggregation (a conditional
  count) now satisfies an expected filter; the analytics layer still checks the number.
- **Diagnostics in run records:** the plan that ran (once validated), its SQL (values are bound
  parameters, not stored) and every rejected planning attempt as attempt, stage (`answer` or
  `validation`), field path and rule code (`evals/diagnostics.py`): invented keys become `*`, no
  message or answer text is stored. Records written earlier still load.
- **Property test fixed** (test only): `test_grouping_by_hostile_column_matches_a_counter` names
  its count `row_count` when the generated column's name is `n` in any case.
- Not changed (awaiting the owner's decision): the two case expectations and the prompt gaps.
- Verified offline only (fake provider): 1721 backend tests passed (unit 1382, API 238,
  integration 101), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43.

### Null for "nothing", prompts v4, two case corrections (2026-10-12)

- **Diagnosis** (a targeted Groq run with the new record diagnostics, 8 cases): every rejected
  first plan had a non-list value, `null`, in optional list fields (`derived` and `having` 8
  times, `measures` 6, `order_by` 5, `filters` and `group_by` 4) and once no `reason`. The plans
  accepted on the second attempt wrote `[]` instead. Each such rejection cost a second planning
  call, caused the free tier's "request too large" refusals and sometimes failed the question.
- **Fix** (`app/llm/structured.py`): before the strict check, a model's answer gets two
  equivalences: `null` in an optional list field is left out (its default, an empty list,
  applies), and a left-out field that allows `null` is `null`. Everything else stays strict;
  plans sent to the API are not normalized ([agents.md](agents.md#32-structured-output)).
- **Prompts:** `planner-v4` keeps the missing group in plain breakdowns (an `is_not_null` filter
  on a group key only for top-N, or when asked) and asks for `[]`, never `null`; `report-v4`
  names the words the grounding check rejects anywhere and asks for method facts stated
  directly; the regeneration request no longer says "rejected because".
- **Evaluation cases:** `compare-extracurricular` no longer requires the `in` filter or the
  words "Yes"/"No" (the ground truth still requires exactly the two groups and their averages);
  `hours-vs-performance` now asks for the average per number of hours instead of how the columns
  "relate", which a correlation also answers.
- Verified offline only (fake provider): 1731 backend tests passed (unit 1392, API 238,
  integration 101), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43. The
  effect on the real model is measured by the next full Groq run (new prompt versions and case
  file: a new run directory).

### Schema sent once, comparison rule, growth case (2026-10-14)

- **Groq run with the v4 prompts** (`eval-runs/groq-final`): 22 of 24 scored cases passed, no
  plan was rejected for its structure (the `null` rule works) and no second planning call was
  needed; 5 of 29 cases were refused as too large for the free tier on the *first* plan
  request (about 7,335 input tokens). A test with `LLM_MAX_OUTPUT_TOKENS=2048` on those 5: 3
  went through (all passed), 2 were still refused, so the answer allowance is not the cause.
- **Cause:** 73% of the planner prompt (12,738 of 17,406 characters) was the answer's JSON
  schema, which also travels with every request as the structured-output schema: the model got
  it twice. **Fix:** `planner-v5` and `ml-planner-v2` no longer repeat it (4,715 characters of
  planner instructions). In plain JSON mode (`json_object`, no schema in the request) the
  OpenAI-compatible provider appends it to the system message, so every request carries it
  exactly once. Field limits stay enforced by the strict model.
- **Comparison rule:** named groups in a comparison ("with and without", "A versus B") leave the
  missing group out (`compare-extracurricular` had returned the missing group as a third one).
- **Evaluation case** `growth-from-a-missing-baseline`: asks "by what percentage" (the model had
  read "how much higher" as a difference, a valid reading), and checks only the alias-free part
  of the warning (the expected text named the offline script's aliases, which no real model
  uses).
- Verified offline only (fake provider): 1737 backend tests passed (unit 1398, API 238,
  integration 101), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43. Whether
  the free tier's request-size refusals are gone is shown only by the next real-model run.

### Real-model evaluation closed (2026-10-16)

- **Final Groq run** (`eval-runs/groq-v5`, planner-v5, report-v4, 29 cases): **27 passed, 2
  failed, none refused as too large**, no plan rejected for its structure, no second planning
  call, no failed call; 188,094 tokens (about 6,500 per question; a plan request about 4,300,
  about 7,500 before). The sales case, refused in every earlier run, passed: the request-size
  fix is confirmed on the real provider. From the first full run: 69% → 93% of scored cases,
  320,435 → 188,094 tokens. All runs and what each found: [testing.md](testing.md#real-model-results-groq-gpt-oss-120b-free-tier).
- **Known limitations** (no wrong number in either): the model can add the missing group to a
  comparison of named groups (`compare-extracurricular`), and can explain an uncomputable value
  with "because", which the grounding check rejects, so the fact-only summary is shown
  (`growth-from-a-missing-baseline`). Accepted rather than chased with further runs.
- Documentation only (testing.md, this file, README); no code changed.

### Cleanup after the real-model evaluation (2026-10-16)

- **Router-stage daily limit** (application): a routing call refused by the account's daily LLM
  limit failed the job as `INTENT_NOT_RECOGNIZED` (422, "could not be classified"). It now keeps
  `LLM_USAGE_LIMIT_EXCEEDED` (429), as at the planning call, and is not retried; malformed,
  wrong-structure and refused routing answers still fail closed as before.
- **ML summary prompt** `ml-report-v3`: names the words the grounding check rejects in an ML
  report (only "predict..." is allowed there). A real Groq prediction job had fallen back to the
  fact-only summary.
- **Evaluation:** a call's recorded latency leaves out its measured pacing wait (records written
  earlier keep their values); the score's reasons describe a plan only once it passed validation
  ("no validated plan" otherwise), so no rejected answer appears in a record.
- **Tooling:** ruff ignores the local `eval-runs/` folder (`extend-exclude`).
- **Decision records:** ADR-031 names the paced command; ADR-025's limitation now points at
  real-provider runs; **ADR-033** records the paced real-model evaluation, `null` as "left out"
  in model answers and the schema sent once.
- Verified offline only (fake provider): 1748 backend tests passed (unit 1408, API 239,
  integration 101), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43.

### Markdown report export (2026-10-16)

- **Download report (.md)** on the job page, above a finished result (right-aligned, the
  existing secondary button): the result as a UTF-8 Markdown file, built in the browser from the
  result already loaded (`frontend/src/utils/report.ts`, `download.ts`). No backend change,
  endpoint, migration or dependency, and nothing is recomputed; failed and cancelled jobs offer
  no report.
- Content and rules in [frontend/README.md](../frontend/README.md#markdown-report): numbers
  formatted as on the page; _Grounded_ only for model text that passed the grounding check;
  every computed row, with a note when the plan's top-N cut the result off; the SQL with its
  bound values (the plan's constants, as on the page); no internal ids, LLM call records,
  prompts, raw plan or rejected answers; text from users, datasets and the model escaped
  (threat 30 in [security.md](security.md)); Cyrillic kept in the content and the file name.
- Verified with the fake provider only: frontend check stage (format, lint, typecheck) and 82
  unit tests passed (+16); the browser smoke test, with the new download step for both
  reports, passed against the running stack after rebuilding the frontend container.

