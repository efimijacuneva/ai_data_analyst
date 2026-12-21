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
| AWS deployment | 🟡 | locally only: `infrastructure/aws/validate.sh` (compose config, ShellCheck, a fake host that starts empty with failure injection, the user data and the first deployment run for real in a throwaway container, backup permissions under real Linux users and capabilities, the leftovers and teardown tools against a scripted AWS CLI); the local production smoke on the release images | Private acceptance environment on one EC2 instance: a host-level IMDS guard applied before Docker starts, an explicit first deployment (`bootstrap.sh`), locked, journalled and drained switches with recovery, releases by image digest, backups to S3 with prepared file ownership, cost safeguards, runbook and teardown tools ([aws.md](aws.md), [runbook.md](runbook.md), ADR-034 to ADR-037), the language model from Parameter Store (Groq by default, off unless set). Nothing provisioned: G1 and G2 need the owner's approval |
| CI/CD | 🟡 | CI: each job's commands run locally (backend gate, evaluation, frontend check, image builds, infrastructure checks); actionlint clean; first run on GitHub follows the owner's push. Release and deployment: the scripts parse, the operator container builds and validates every Terraform root; never run against AWS | CI (`ci.yml`, ADR-016) with a CRITICAL vulnerability gate and an infrastructure job; no CI identity in AWS (the Free plan refuses OIDC providers, ADR-037): the owner's `release.ps1` (build if new, push missing tags, scan and smoke the digests) and `deploy.ps1` (the deploy document), Terraform and the scripts in a pinned operator container with the owner's `aws login` session; rollback, recover and status from the host alone |
| Terraform | 🟡 | `fmt -check`, `init -backend=false` and `validate` of every root (Terraform 1.17.0, AWS provider 6.70.0), Trivy config clean with listed accepted findings; no plan against AWS | `bootstrap` (state bucket), `shared` (ECR, budget, Session Manager), `environments/acceptance` (VPC, instance, IAM, buckets, SSM, logs, alarms, idle stop) in eu-north-1; ADR-017, ADR-037 |
| End-to-end acceptance | ⬜ | the A0-A9 evaluation tested on complete and on omitted or corrupted evidence (each case fails for its reason); the combined maximum's overlap measurement tested | `scripts/acceptance.py` ready; the run needs the provisioned instance ([testing.md](testing.md#the-a0-a9-harness)) |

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
- [x] AWS deployment is documented (design, runbook, teardown inventory; not provisioned)
- [x] Terraform validates (locally, in the pinned image; no plan against AWS)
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


### Memory for a small server (2026-10-21)

- **MLflow job system off** (`infrastructure/docker/mlflow/Dockerfile`): MLflow 3 started a job
  runner and seven queue consumers for its GenAI features by default; the application does not
  use them. Idle MLflow 1,734 → 360 MiB, the application containers idle 2,465 → 1,086 MiB and
  after the ML smoke test 2,952 → 1,584 MiB; tracking, artifacts, model downloads and the UI
  verified unchanged.
- **Spreadsheets read in chunks** (`app/services/data/ingestion.py`): every 100,000 cells become
  Arrow arrays instead of all rows staying Python objects; the columns are exactly those of one
  pass (checked against the previous implementation over generated sheets, 10,000 once
  locally). The largest file the limits allow (9.4 million cells): 668 → 362 MiB, same time.
- **Model cache size** `ML_MODEL_CACHE_SIZE` (default 8, unchanged; 0 = no cache).
- **Production-like stack** `infrastructure/docker/compose.prodlike.yml`, separate from the
  development stack: runtime images, small-server settings (one job at a time, 768 MiB per
  training, 256 MiB per query, two cached models, thread pools and malloc arenas for two CPUs,
  PostgreSQL with 32 MB of shared buffers), two CPUs, a fixed network trusted for client
  addresses, a stable worker name. Upload and ML limits are the defaults.
- **Memory benchmark** `scripts/memory_benchmark.py` (standard library only): cgroup sampling
  from a separate container, the smoke scripts, the browser test, the largest allowed inputs, a
  concurrency test, and the P1–P7 criteria ([testing.md §6](testing.md#6-memory-and-capacity-benchmark-production-like-stack)).
- **Result:** within 1.5 GiB for the containers everything works, but only with swap (about
  250 MiB in normal use, 510 MiB with the largest inputs), and concurrent CPU-heavy operations
  are 2.7–2.9× slower on two CPUs: a 2 GiB server suits a lightly used demo, 4 GiB is the
  reliable size ([aws.md](aws.md#7-memory-budget)). P1–P3, P6 and P7 pass;
  P4 and P5 fail.
- **Found, not changed:** a forkserver process (about 135 MiB) stays in the API and in the
  worker after their first training; an explicit training runs inside the API request (its
  largest memory peak); and, as before, a spreadsheet column mixing dates and numbers stores the
  numbers as dates (0 becomes 1970-01-01).
- Verified with the fake provider only: 1763 backend tests passed (unit 1422, API 240,
  integration 101), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43; frontend
  check stage and 82 tests passed; the three smoke scripts passed on both stacks and the browser
  smoke test on the production-like stack.

### Production hardening (2026-10-21)

- **Admission control** (`app/core/admission.py`): trainings (the API's explicit training and ML
  jobs' training step), upload processing and analytical queries (direct and in analysis jobs)
  each run only while holding one of their kind's slots (1, 1, 2 by default), shared by the API
  and every worker through Redis leases that their holder renews; a crashed holder's slot frees
  itself after one lease. Requests wait 30 s, then `503 SERVER_BUSY` with `Retry-After`; jobs wait
  up to 10 minutes and stop waiting when cancelled or past their deadline; one slot per thread
  (no deadlock); per-process slots if Redis is unreachable. API contract: one new 503 code,
  documented in the OpenAPI responses and [api.md](api.md); the web UI shows "Server busy" with
  the wait.
- **Spreadsheet correctness:** a column keeps a type only when combining its cells loses nothing
  (whole numbers with decimals, dates with datetimes); every other mix is exact text. Fixes the
  silent conversion of a number among dates into 1970-01-01.
- **Model cache:** concurrent requests for a model not in memory share one download and integrity
  check; a failed load reaches every waiter and is not kept.
- **PostgreSQL** ([database.md](database.md)): production roles `ada_migrator` (schema),
  `ada_app` (rows only) and `ada_mlflow` (its own database) with least privilege, default
  privileges and connection limits; `MIGRATION_DATABASE_URL` for Alembic; a memory and
  connection budget for 4 GiB with durability settings stated and data checksums; the test
  database only where asked for; backup and restore scripts (restore refuses an existing
  database). Verified in a throwaway cluster by `scripts/verify_database_setup.py` (26 checks,
  which also found and fixed a `restore.sh` bug). No existing database or volume was changed.
- **Benchmark:** a telemetry completeness gate, the Docker VM's and each container's process
  memory, the tested configuration, latency per phase, checks of only the MLflow runs it
  created, adversarial spreadsheets, and no overwriting of earlier results. Runs D and E on the
  hardened stack (4 GiB thresholds): every workload passed, at most 1.8 GiB for the containers,
  no OOM kill or restart, 13 of this run's MLflow runs complete; P4 and P5 fail on the strict
  no-swap rule (a few MiB swapped by the Docker VM) and on time under concurrency (trainings take
  turns by design) ([testing.md §6](testing.md#after-the-hardening-runs-d-and-e-4-gib-thresholds)).
  Runs A–C (2 GiB) are kept unchanged.
- Not changed, for a separate decision: explicit-plan training still runs in the API request
  (moving it to the worker would change `POST /models` to return a job); the forkserver process
  stays after a first training.
- Verified with the fake provider only: 1821 backend tests passed (unit 1463, API 252,
  integration 106), 99% branch coverage, ruff and mypy strict clean, evaluation 43/43; frontend
  check stage passed with 83 tests (one run failed one timing-dependent login test, which then
  passed in three full reruns and the rerun of the check stage).

### Admission and recovery hardening (2026-10-22)

Implemented after an independent review that failed the previous hardening's sign-off.
No API contract changed; the synchronous training endpoint stays.

- **Admission fails closed** (`app/core/admission.py`): no per-process fallback. Without Redis
  nothing heavy is admitted: a request answers `503 SERVER_BUSY` after 5 s, a job fails
  `SERVER_BUSY` after its 600 s wait (never retried). `ADMISSION_STORE` (`redis` by default,
  needs a Redis broker; `memory` only when chosen). Production refuses `ADMISSION_ENABLED=false`,
  the memory store and inline isolation. A job's cancellation is checked before its first
  attempt and right after it gets a slot.
- **Lost leases stop the work** (`app/core/isolation.py`): training (reading the columns,
  preparing, fitting), upload processing (parsing, Parquet, profiling) and queries (reading,
  executing) run in child processes of a fork server, killed with SIGKILL when the slot is
  revoked: a third of a lease before it can run out without a confirmation, or at once when the
  lease is found gone. Every Redis call is waited for only until its caller's deadline. A marker
  key pauses admissions for one lease after Redis loses its data. Children die with the process
  that started them; a cancelled job or one past its deadline kills its child within 2 s.
  `DATA_ISOLATION` (`process`, required in production). DuckDB is not preloaded in the fork
  server (its address-space reservation counted against the training memory limit).
- **Model cache:** a waiter whose download is stuck answers `503 ML_TRACKING_UNAVAILABLE`
  instead of downloading again; one new download may replace a stuck one.
- **PostgreSQL** ([database.md](database.md)): the application role can no longer write the
  migration version table; backups carry a row-count manifest from their own snapshot and
  checksums; a restore drill in a throwaway server marks verified backups; retention keeps the
  newest complete and the newest verified backups; restores run in one transaction into a
  database nobody may connect to until its counts match; the memory figure is documented as an
  estimate, not a bound; the off-server backup and MLflow recovery plan is in [aws.md](aws.md).
- **Web session:** a 401 ends only the session its request was sent with; the flaky login test
  waits for the request it checks.
- **Benchmark:** per-operation split of broker queue, admission wait and active time under
  concurrency; the Docker VM's swap activity; PostgreSQL connections; a mixed-type spreadsheet
  at the upload limit; prospective 4 GiB acceptance criteria (A0–A9), not run.

**Verified:** backend ruff, format and strict mypy clean; the full backend suite, 1868 tests
passed, 99% branch coverage ([testing.md](testing.md#4-running-the-tests)); 90 frontend tests, ESLint, `tsc`, Prettier; the
offline evaluation (43/43); `scripts/verify_database_setup.py` (48/48); the session race tests
20 times in a row; the failure drills on the production-like stack (Redis stopped, restarted,
its admission state deleted, the API killed during a training: [security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)).
Benchmark runs F, G and H ([testing.md §6](testing.md#6-memory-and-capacity-benchmark-production-like-stack)):
Run F found a training memory regression (fixed: DuckDB no longer preloaded) and an invalid
generated spreadsheet (fixed); Run G passed both, but one browser check did not wait for the
page (fixed); Run H, on the final code, passed P0–P3 and P5–P7 and failed P4 on the strict
no-swap rule (the Docker VM's own swap). Runs A–E keep their results.

**Not yet shown:** the 4 GiB size, which needs the acceptance run on a real 4 GiB server; the
limits of section 7 of [security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)
(an unkillable process in uninterruptible I/O, clock jumps on the Redis host, frozen processes,
a Redis with failover, the rate limiter's own Redis calls).

### Production safety fixes (2026-10-22)

Implemented after a second independent review (pass with conditions; no provisioning or public
deployment). No API contract changed.

- **Admission state** (`app/core/admission.py`): each kind's leases are one Redis hash with no
  expiry (`ada:admission:v2:{kind}`) that records the `run_id` of the Redis server that wrote
  it. Missing (lost, deleted, evicted) or written by another server (a restart, a restored or
  rolled-back copy), it pauses that kind for one lease, and old holders whose leases are
  missing are stopped first; a surviving lease is kept. Holders are mirrored into the previous
  version's set and its holders are counted, so both versions can run during an upgrade. At
  most 16 store calls in flight per process; a grant that arrives after its caller gave up is
  returned at once.
- **Child answers** (`app/core/isolation.py`): read in pieces between the slot, cancellation
  and time checks, and capped (64 MiB; a training's four times `ML_MAX_MODEL_MB` plus 64 MiB):
  a child stalled mid-answer is killed and reaped like any other.
- **Memory:** optional `UPLOAD_MAX_MEMORY_MB` and `QUERY_MAX_MEMORY_MB` (off by default) limit
  the upload and query children, counted from their starting size; `ML_MAX_MODEL_LOADS` (2)
  bounds model loads per process, hanging ones included. The claim that admission bounds
  memory is corrected; what each limit does not cover is listed
  ([security.md §8](security.md#8-memory-what-is-limited-and-what-is-not)).
- **Rate limits** (`app/core/counters.py`): a Redis call waits 0.25 s at most, then Redis is
  not asked for 10 s and limits count in the process (weaker than shared counts: per process,
  from zero); the LLM usage limit still fails closed, after 1 s at most.
- **Backups** ([database.md](database.md#7-backup-and-restore)): restores require checksums
  and a manifest unless `--allow-unverified`; unique backup names and one backup at a time
  per folder; a `.verified` marker holds the checksum of the files it verified and a stale
  one counts for nothing; the drill re-checks the files at the end.
- **Web session:** overlapping logins, a logout during a login and a failed `/auth/me` cannot
  leave the wrong session or one without a user; the login page navigates only when its login
  took effect.
- **AWS design** ([aws.md](aws.md)): the instance role is limited to `datasets/*` and
  `mlflow/*` (no deletion of MLflow artifacts, no `DeleteObjectVersion`) and may only add
  backups to a bucket of their own, with versioning, Object Lock, explicit denies and a restore
  operator role; the shared instance role is documented as such. Nothing is created.
- **Benchmark:** P0 also checks that the measurement is sound (the same containers, no empty
  samples, the connection probe, admission telemetry, no negative active time); `recheck`
  applies those checks to earlier runs without writing anything (Runs A–H keep their files
  and verdicts; no problem found in what they recorded). Admissions are opened with the new
  keys.

**Verified:** backend ruff, format and strict mypy clean (221 files); the full backend suite,
1892 tests passed (unit 1519, API 259, integration 114), 99% branch coverage; the frontend
check (Prettier, ESLint, `tsc`, 96 tests); the offline evaluation (43/43, scripted model);
`scripts/verify_database_setup.py` (56/56); the documentation's links and anchors. The drills
on the production-like stack (its own Redis, network and volumes; the development stack and
other projects untouched, checked before and after), with the new images: Redis stopped
before an upload (`503 SERVER_BUSY` after 6 s; after the restart the first upload met the
pause and answered 503 after 30 s, a later one 201); Redis stopped during a training
(revoked 20.0 s after the grant, the step stopped with 10 s to spare); Redis restarted during
a training (new `run_id`, the pause logged, the training finished unrevoked, a waiting job
admitted after the pause and the training); the admission state deleted or rolled back during
a training (revoked as lost 7 s later, the waiting job admitted only after the pause, about
31 s, and after the training's child was gone); the API killed during a training (its child
gone; the waiting job admitted once the lease ran out, 31 s after the grant). Results:
`.benchmark-out/failure-tests-redis-v2.json`.

**Not yet shown:** the 4 GiB size and memory safety under combined workloads on the target
server (no benchmark run after these changes; Runs A–H keep their results); the optional
child memory limits' values for that server; the off-server backup design in AWS (nothing is
created); and the limits in sections 5, 7 and 8 of [security.md](security.md) (an unkillable
process, clock jumps on the Redis host, frozen processes, a Redis with failover, per-process
rate limits during an outage, the pause after a Redis restart).

### Private AWS acceptance environment, prepared locally (2026-10-22)

Implemented and validated on the laptop only, after the owner's approval of the plan for local
work. **No AWS call was made, nothing was provisioned, no Terraform plan or apply was run, no
real model was called.** No API contract changed.

- **Backend fixes found on the way:**
  - the rate limiter's in-process fallback is bounded (50,000 windows; the soonest to expire go
    first);
  - `python -m app.core.admission_status` (`status`, `open`, `wait-drained`, `cleanup-legacy`)
    lets a deployment wait for a drained Redis and open admissions on a fresh one; upgrades are
    drained only (mixed versions are not supported);
  - a child's answer is read into one preallocated buffer (peak under 2.2 times its size,
    tested), and each heavy step logs its size;
  - a child that dies under a configured memory limit answers that limit's 422, and a workbook
    parser's `MemoryError` is no longer reported as a malformed file.
- **The environment** (ADR-034, ADR-035, ADR-036; [aws.md](aws.md), [runbook.md](runbook.md)):
  - Terraform: `bootstrap`, `shared`, `environments/acceptance` and two modules;
  - one `c7i-flex.large` with no inbound rule and no key pair, reached through Session Manager;
  - least-privilege roles, a backup bucket that only grows, enforced by its policy;
  - the production compose stack and the host scripts (drained deploys with rollback, backups to
    S3);
  - cost safeguards that do not depend on the application (auto-stop, expiry, idle stop, budget
    alerts, which are not a cap), and a teardown inventory.
- **CI/CD:**
  - a CRITICAL vulnerability gate on the images, and an infrastructure job;
  - a manual, approved deployment workflow (OIDC, ECR, an SSM document) that smokes the exact
    images before pushing them; replaced on 2026-11-30 by the owner's own release and deploy
    scripts (ADR-037: the account's Free plan refuses OIDC providers).
- **Acceptance:** `scripts/acceptance.py` evaluates A0-A9 from a run's own files, with the
  thresholds fixed in the script; the benchmark gained the combined maximum
  ([testing.md](testing.md#the-a0-a9-harness)).

**Verified:**
- backend ruff, format and strict mypy clean (223 files);
- the full backend suite, 1908 tests passed (unit 1524, API 262, integration 122), 99% branch coverage;
- the frontend check (Prettier, ESLint, `tsc`, 96 tests);
- the offline evaluation (43/43, scripted model);
- `infrastructure/aws/validate.sh` (Terraform fmt and validate of three roots, Trivy, ShellCheck, compose config, 46 infrastructure tests, actionlint);
- `scripts/verify_database_setup.py` (56/56);
- the local production smoke on the release images: 44/44 with calibration, then 45/45 with the
  final settings (the API smokes, the browser smoke, the largest workloads, the combined maximum
  9/9, backup, drill, upload to the emulator, restore)
  ([testing.md](testing.md#the-local-production-smoke-before-any-instance)).

**Not yet shown** (needs the instance, after G1 and G2):
- the 4 GiB size (A0-A9);
- IAM's evaluation of every policy;
- S3's enforcement of conditional writes and Object Lock;
- the minimal SSM-agent permissions and Session Manager;
- the IMDS guard on Amazon Linux;
- the CloudWatch agent's metrics and the alarms;
- what the Free plan permits (console checks in [aws.md](aws.md#13-before-g1-and-g2-and-what-only-aws-can-show)).

### Infrastructure review fixes (2026-10-23)

An independent review of the AWS preparation found it unready (FAIL). Fixed and tested locally;
**no AWS call was made, nothing was provisioned, no Terraform plan or apply was run, no real
model was called.** No API contract changed. Details: [security.md](security.md) ("Infrastructure
review"), [aws.md](aws.md), [testing.md](testing.md#the-aws-preparation-its-review-and-what-the-tests-show).

- **First deployment** (`bootstrap.sh`, separate from `deploy.sh`): on a host that has only what the
  user data prepared, it establishes the IMDS guard check, the secrets, the images, the backups
  volume, the database (a half-initialised volume is refused, never dropped) and the stack,
  verifies them, and only then installs the units and commits; a failure stops what it started.
- **IMDS isolation at every boot:** a host-level guard (iptables `raw` table, the app bridge's
  fixed name and subnet) installed by the user data and applied by Docker's own unit before every
  daemon start (fail closed); a minute timer restores a missing rule; Docker waits for the
  secrets; IMDSv2 token probes from allowed and denied containers in `verify.sh`.
- **Switches:** the lock before the state; one atomic state file; a journal that blocks every
  switch and backup until `recover` (also at boot); every way back drained first; rollbacks never
  migrate; a failed stop restarts the old release; the state committed after the units.
- **Releases by digest:** `ada-install-bundle` records the four digests; compose runs images by
  digest; the workflow's release job (no reviewer) pushes only missing tags and scans and smokes
  exactly the digests, with the HIGH findings in its summary; the deploy job waits for approval;
  rollback, recover and status run from the host alone. Two roles: release (ECR) and deploy (SSM).
- **Backups under Linux permissions:** the volume is postgres's (0750, files 0640) via a
  `prepare-backups` service (CHOWN, FOWNER, DAC_READ_SEARCH); `backup.sh`, the drill and
  `restore.sh` as postgres; the uploader through group 70; the operator's drill on a private copy.
- **A0-A9:** evidence bound to one run, release and its digests, with the measured files'
  checksums; every criterion derived from recorded values; missing or malformed evidence fails;
  503s only when provoked and recorded; all drills required, judged from their own times (lease
  order, the killed API's child gone, the replacement's timing). The combined maximum measures
  the slot and model-load intervals from the logs, with host telemetry during them.
- **Teardown:** `leftovers.sh` answers only when every check answered (INCOMPLETE otherwise);
  `empty-backup-bucket.sh` empties the Object Lock bucket after its retention, never with the
  bypass. **Identities:** IAM users with MFA or IAM Identity Center for the restore role; session
  ARNs refused. **Terraform:** the instance after its route and permissions; new alarms for a
  restored IMDS rule, a failed first boot and failed switches. **Docs:** container secrets do reach
  Docker's configuration on disk (corrected).
- **Found by the new tests and runs:** the second `prepare-backups` run needed DAC_READ_SEARCH;
  `empty-backup-bucket.sh` read a failed listing as empty; `backup-policy-check.sh` read the old
  state file; the host bundle lacked the new PostgreSQL scripts (the tests now build the bundle
  from its Dockerfile); the smoke's backups ran as root; the first stricter combined maximum hit
  the per-user query limit and measured continuity where it should sum.

**Verified:**
- backend ruff, format and strict mypy clean (223 files);
- the full backend suite, 1909 tests passed (unit 1524, API 263, integration 122), 99% branch coverage;
- the frontend check (Prettier, ESLint, `tsc`, 96 tests);
- the offline evaluation (43/43, scripted model);
- `scripts/verify_database_setup.py` (56/56);
- `infrastructure/aws/validate.sh`: Terraform fmt and validate of three roots, Trivy, ShellCheck, compose config, 182 infrastructure tests, the fresh-host run, 14 permission checks under real Linux users and capabilities, actionlint;
- the local production smoke on the rebuilt release images: 48/48 (the API smokes, the browser smoke, the largest workloads, the combined maximum achieved: the upload and the training held their slots together for 83.1 s, every slot at once for 66.9 s of it, two model loads overlapping in it; the backups as production does them).

**Not yet shown** (needs the instance, after G1 and G2): everything AWS evaluates (IAM, S3's
conditional writes and Object Lock, SSM, the alarms); the guard on AL2023's kernel and Docker at a
real boot and the probes' real answers; systemd's own ordering; the deploy workflow on GitHub; the
4 GiB size (A0-A9).

### Infrastructure review, second round (2026-10-23)

A second independent review of the AWS preparation found it still unready (FAIL): A0-A9 could
pass on incomplete evidence, an interrupted first deployment was unsafe, and six smaller
findings. Fixed and tested locally; **no AWS call was made, nothing was provisioned, no Terraform
plan or apply was run, no real model was called.** No API contract and no acceptance threshold
changed. Details: [security.md](security.md) ("Infrastructure review, second round"),
[aws.md](aws.md), [testing.md](testing.md#the-aws-preparation-its-review-and-what-the-tests-show).

- **A0-A9 fail closed:** an explicit list of the 17 workloads the benchmark runs, each required
  exactly once, ok and inside the run; the combined maximum against the slots and model-load limit
  in the release's own settings; an unreadable or unparsable `/proc` counter recorded as missing,
  never zero; the API-crash drill judged against the dead holder's lease expiry read from Redis
  0.5 s after the kill, and the pauses against the reopening time Redis recorded; the whole
  release identity (run id, tag, image repositories, tags and digests, host bundle digest, the
  images running) checked in every file. The review's 21 counterexamples are tests.
- **An unresolved first deployment:** its journal is never overwritten; only its own release
  resumes it; another waits for `recover`, which stops every container of the stack first (with
  nothing committed it starts nothing, and again changes nothing); a failed stop or cleanup keeps
  the journal and blocks.
- **The database:** the init script ends with a completion marker the first deployment waits
  for, then `postgres/check-setup.sql` checks the setup itself (attributes, memberships, owners,
  CONNECT, schema CREATE, default privileges, production.conf's settings in effect), on a real
  cluster set up right and 16 ways wrong (`verify_database_setup.py`).
- **Smaller fixes:** the teardown removes the backup-policy check's objects once unlocked;
  `leftovers.sh` counts the project's alarms; an IMDS probe that cannot run is BROKEN, never
  denied; on a committed host Docker and the stack wait for the secrets (`ada-secrets-gate`,
  retried, an alarm); a dry run pulls, starts, records and commits nothing, its lock and reads
  documented (`host_dry_run` in the workflow).
- **Found by the new tests and runs:** `ada-install-bundle --dry-run` installed the bundle (its
  argument was read after the digests overwrote it); the test Docker stand-in read `psql -f` as
  a compose file; `permissions_check.py` could catch PostgreSQL's init server shutting down
  (it now waits over TCP).

**Verified:**
- backend ruff, format and strict mypy clean (223 files);
- the full backend suite, 1909 tests passed, 99% branch coverage;
- the frontend check (Prettier, ESLint, `tsc`, 96 tests);
- the offline evaluation (43/43, scripted model);
- `scripts/verify_database_setup.py` (75/75);
- `infrastructure/aws/validate.sh`: Terraform fmt and validate of three roots, Trivy, ShellCheck, compose config, 282 infrastructure tests, the fresh-host run, 14 permission checks under real Linux users and capabilities, actionlint;
- the host bundle built from its Dockerfile (the setup check included), and the benchmark sampler's parsing on a real kernel's `/proc`. No new production smoke: the release images are unchanged, and the last one (smoke 9, 48/48) is kept as it is.

**Not yet shown** (needs the instance, after G1 and G2): everything AWS evaluates (IAM, S3's
conditional writes and Object Lock, SSM, the alarms); the guard and the secrets gate under
AL2023's systemd and Docker at a real boot, and the probes' real answers; the deploy workflow on
GitHub; the 4 GiB size (A0-A9).

### Infrastructure review, third round (2026-10-24)

A third independent review accepted the deployment fixes and the interrupted first deployment,
and returned FAIL on the acceptance evidence (false passes) and on PostgreSQL's first start.
Each counterexample was reproduced first against the code as it was (16 false passes of the
evaluator; the first deployment refusing a correctly initialised database), then fixed. **No AWS
call, no provisioning, no Terraform plan or apply, no real model call.** No API contract and no
acceptance threshold changed. Details: [security.md](security.md) ("Infrastructure review, third
round"), [testing.md](testing.md#the-a0-a9-harness), [database.md](database.md).

- **Telemetry:** one strictly ordered series of strict-JSON host samples inside the run; invalid,
  repeated or out-of-order timestamps, contradictory or backwards counters invalidate it; it must
  cover the measured run and the every-slot window, their ends included (no 5 s gap, 0.9 and 0.8
  samples a second); the swap-in rate comes from real pairs of samples or is not measured (fail).
- **Counters:** OOM kills, restarts and OOMKilled in an exact per-service schema; the collector
  records an unreadable counter as null, never 0 or false.
- **Phases:** every manifest entry validated before use (null, strings, malformed objects,
  duplicates, unexpected phases, invalid or overlapping times reported, never skipped).
- **Runtime configuration:** the api's and worker's effective capacity settings (the app's own
  get_settings() in each container), their image by digest, bound to the release's settings file
  and constant through the run; `run` and `drills` refuse to start otherwise; the combined
  maximum tests exactly the release's model-load limit (no longer capped at two), the drills its
  lease. `env/acceptance.env` states `ADMISSION_LEASE_SECONDS=30` (the default).
- **PostgreSQL's first start:** `wait-final-server.sh` waits (bounded) for the final server over
  TCP; the production health check asks over TCP; `check-setup.sql` refuses the image's init
  server; the marker is read once the final server is up.
- **Contract test:** the real collector (`run`, `drills`, `browser`, `record`) into the real
  evaluator against a stand-in stack; incomplete collections fail.
- **Found on the way:** the old evaluator's own passing fixture put the every-slot window outside
  its phase (the new interval check caught it).

**Verified:**
- backend ruff, format and strict mypy clean (223 files); the full backend suite, 1909 tests passed, 99% branch coverage;
- the frontend check (Prettier, ESLint, `tsc`, 96 tests); the offline evaluation (43/43, scripted model);
- `scripts/verify_database_setup.py` (79/79), including the image's init server held open: the marker there first, the setup check refusing it, the wait timing out on it and returning only with the final server;
- `infrastructure/aws/validate.sh`: Terraform fmt and validate of three roots, Trivy, ShellCheck, compose config, 390 infrastructure tests (the 61 counterexamples and the contract test among them), the fresh-host run, 14 permission checks, actionlint;
- the local production smoke on the rebuilt release images (`production-smoke-10`): 51/51, with the database checked as the first deployment checks it and the combined maximum on the release's capacity (the upload and the training together for 62.8 s, every slot at once for 40.6 s of it, two model loads at once).

**Not yet shown** (needs the instance, after G1 and G2): everything AWS evaluates; the guard and
the secrets gate at a real boot; the collector on the instance (journalctl, the awslogs driver's
local logs, the real Redis and containers); the deploy workflow on GitHub; the 4 GiB size (A0-A9).

### AWS Free plan: releases from the owner's laptop, eu-north-1 (2026-11-30)

The account is a Free plan project in the new AWS sign-in experience, in eu-north-1 (Stockholm).
Its AWS-managed service control policy refuses IAM OIDC providers, so the GitHub deployment
workflow could never reach AWS (confirmed by AWS Support; ADR-037). **No AWS call, no
provisioning, no Terraform plan or apply.** No API contract, no switch logic on the host and no
acceptance threshold changed. Details: [decisions.md](decisions.md) (ADR-037),
[runbook.md](runbook.md), [aws.md](aws.md).

- **No CI identity in AWS:** the OIDC provider, the release and deploy roles and
  `github_repository` are gone from `shared`; `.github/workflows/deploy.yml` is removed; CI is
  unchanged.
- **The owner's tools (Windows, PowerShell):** `scripts/aws/ops.ps1` runs Terraform and the
  `*.sh` scripts in a pinned operator container (`infrastructure/aws/ops.Dockerfile`: AWS CLI
  2.42.7, Terraform 1.17.0) with the laptop's `aws login` session; Terraform gets it through a
  `credential_process` profile, since the AWS SDK for Go v2 cannot read such a session, and keeps
  its working data in a Docker volume. `release.ps1` (the former release job's steps),
  `deploy.ps1` (the deploy document, by digest, and its outcome), `host.ps1` (status, start,
  stop, port forward, shell).
- **Region:** eu-north-1 and eu-north-1a by default (`c7i-flex.large` is offered there and
  free-plan eligible).
- **Identities (D16):** `restore_operator_identity = "sign_in_role"`: the restore role trusts the
  sign-in's project role (`role/managed/AccountFullAccessRole`, its path included).
- **The language model on AWS:** optional settings and key in Parameter Store
  (`scripts/aws/set-llm.sh`, Groq's `openai/gpt-oss-120b` by default; the key read at a prompt
  that does not echo it); `fetch-secrets.sh` takes all of them or none, writes the settings into
  `config.env` and the key into `llm.env`, which only the worker reads; the secrets gate needs
  `llm.env` too. The smoke and the acceptance run keep the offline demo model.

**Verified:**
- `infrastructure/aws/validate.sh`: Terraform fmt and validate of three roots, Trivy, compose
  config, 412 infrastructure tests (22 new: the model's parameters in `fetch-secrets.sh`,
  `set-llm.sh` against a recording AWS CLI), the fresh-host run, 14 permission checks,
  actionlint; ShellCheck found one warning in the new entrypoint, fixed and checked again clean;
- the operator container builds; `ops.ps1` validates all three Terraform roots in it; its
  `credential_process` profile fails locally with "reauthenticate with 'aws login'" when no
  session exists (a stand-in configuration, no AWS call);
- the PowerShell scripts parse in Windows PowerShell 5.1; the deploy parameters serialise as the
  document expects.

**Not yet shown** (needs the owner's session and the account): the container using the laptop's
`aws login` session (`ops.ps1 check`; `ops.ps1 login` signs in inside it otherwise), the
`credential_process` refresh during a long apply, `release.ps1` and `deploy.ps1` against ECR and
SSM, the model called from the instance; and everything listed before.

### First release from the laptop: the registry login and the CRITICAL gate (2026-12-07)

The first `release.ps1` run stopped twice, before anything was pushed. No API contract, no host
logic and no acceptance threshold changed.

- **Registry login on Windows:** ECR's password for an `aws login` session is longer than the
  Windows Credential Manager behind Docker Desktop's `credsStore` accepts ("The stub received
  bad data"). `release.ps1` now keeps the login in a Docker config of the run's own, used only
  by login, push and pull, and deleted at the end; it holds a placeholder entry, since a config
  with no entry falls back to that same store.
- **The CRITICAL gate (D9) stopped the release:** fixable CRITICAL findings in three images.
  Cause: the bases are referenced by tag, and old copies cached on the laptop were built on.
  `release.ps1` now builds with `--pull`.
  - backend: `certifi` 2026.7.22 → 2026.11.20 (and, for HIGH findings, `GitPython` 3.2.1,
    `dnspython` 2.9.2, `pyasn1` 0.6.5; `uv lock --upgrade-package`, nothing else moved);
    Debian's updates applied in the image;
  - frontend: `nginxinc/nginx-unprivileged:1.31-alpine-slim` instead of `1.28-alpine` (the
    1.28 branch gets no more images; the stable 1.30 images still had CRITICAL fixes
    outstanding); Alpine's updates applied in the image;
  - MLflow server: `v3.18.0` instead of `v3.16.1` (CRITICAL fixed in 3.17.0), Debian's
    updates, `setuptools` 84.2.1. **3.18.0 adds five schema migrations:** a new database is
    created current; an existing one (the local development database) needs
    `mlflow db upgrade` once before the 3.18 server starts on it. The backend keeps the
    `mlflow-skinny` 3.16.1 client. The 3.18.0 image's SQLAlchemy 2.1 opens `postgresql://`
    with psycopg 3, so the image installs `psycopg[binary]` 3.3.6 (the backend's version)
    instead of `psycopg2-binary`: the next release's smoke stopped on "No module named
    'psycopg'", MLflow never healthy (its images were pushed, never deployed).

- **The first deployment stopped at step 4/6** (release `sha-399ec17…`): Redis "unhealthy" a
  second after it started. `fetch-secrets.sh` wrote `redis.conf` 0440 for group 999, but the
  Alpine redis image runs the server as uid 999 with **gid 1000**: Redis could not open its
  configuration ("Permission denied", exit 1). It is now written for group 1000 (`/run/ada`
  is 0700 root, so on the host only root reaches it), and `test_scripts.py` checks the group.
  The local smoke could not see it: there the file comes from a Windows folder, whose
  mounts ignore Linux permissions. The failed run stopped what it started and cleared its
  journal; nothing was committed.
- **The first deployment succeeded** (release `sha-105428c…`, the host's command `Success`),
  but `deploy.ps1` could not show its output: into a pipe, the AWS CLI writes text in the
  Windows code page and stopped at a `→` ("'charmap' codec can't encode character", exit
  255). `common.ps1` now sets `PYTHONUTF8=1` and reads native output as UTF-8, for every
  operator script.

**Verified** (locally, no AWS call):
- the output failure reproduced with the same call (`ssm get-command-invocation`, text output,
  captured by PowerShell) against a local stand-in endpoint with dummy credentials: exit 255
  before, the output intact with `common.ps1`'s settings;
- the Redis failure reproduced with the production flags and a configuration file on a Linux
  file system (a Docker volume): group 999 gives "Fatal error, can't open config file ...
  Permission denied", exit 1; group 1000 starts and answers PONG; the 412 infrastructure tests
  (validate.sh's own invocation) and ShellCheck pass;
- the login error reproduced with a 3,600-character password against a local registry; with the
  run's own config, login, push and pull succeed; the config is removed when the script stops
  on an error;
- the three images rebuilt with `--pull` and scanned with the release's own Trivy: no fixable
  CRITICAL and no fixable HIGH finding in any of them;
- the frontend image serves the app and `/healthz` as uid 101 with its security headers;
- the MLflow 3.18.0 image, healthy, with the backend image's 3.16.1 client: a run with
  parameters, metrics and tags, a 64 KiB artifact uploaded and downloaded identical through the
  server, the run found again;
- `GitPython` behaves as before in the backend image (no `git` executable there in either
  version; the application does not import it);
- with psycopg 3: the local production smoke (`run_smoke.py --skip-heavy --skip-calibration`,
  the release's options, images built from the working tree): all checks passed, MLflow healthy
  on PostgreSQL, the agent, ML and jobs API smokes, the browser smoke, the backups and the
  restore drill (the MLflow database at 71 tables); the MLflow image still without fixable
  CRITICAL or HIGH findings.

### The first upload on the AWS host: the upload memory limit (2026-12-07)

The first upload on the deployed host, a 15-row CSV, was refused: "Processing the file needed
more memory than UPLOAD_MAX_MEMORY_MB allows." No API contract, no host logic and no
acceptance threshold changed.

- **Cause:** the upload's child process runs under `RLIMIT_DATA` (1024 MiB on the host), which
  counts committed memory. pyarrow's allocator (mimalloc) reserves memory 1 GiB at a time and,
  where the kernel overcommits, commits each reservation at once. When that first reservation
  fits under the limit, it takes all of it: the next allocation fails, native code aborts the
  child (exit -6), and the API reports that as the limit. On the laptop the reservation came
  back unaligned at 1024 MiB, mimalloc fell back to a smaller one, and the smoke's uploads
  passed; at 1025 MiB it fails there too. The training (768 MiB) and query (512 MiB) limits
  are below 1 GiB, so their first reservation always fell back; the local default for
  training (2048 MiB) lost half of its budget to it.
- **Fix:** the backend image sets `MIMALLOC_ARENA_EAGER_COMMIT=0`: mimalloc reserves without
  committing and commits pages as they are used, so a limit counts the step's data.
- `test_child_memory_limits.py`: an upload under a 1025 MiB limit succeeds.

**Verified** (locally, no AWS call):
- the released backend image (`sha-105428c…`, the acceptance settings): the 15-row file and
  `sales.csv` fail under a 1025 MiB limit (exit -6, mimalloc's 1 GiB arena committed) and
  pass with `MIMALLOC_ARENA_EAGER_COMMIT=0` at 512, 1024 and 1025 MiB (and with Arrow's system
  allocator, the alternative not taken: it would change the allocator the limits were
  calibrated with);
- the new test fails with the old setting (`MIMALLOC_ARENA_EAGER_COMMIT=2`) and passes with the
  image's; the backend suite in the rebuilt development image: 1,910 passed; ruff and mypy clean;
- the local production smoke (`run_smoke.py --skip-heavy --skip-calibration`, images built from
  the working tree, `UPLOAD_MAX_MEMORY_MB=1024`): 43 checks passed, every upload 201; that
  runtime image uploads the 15-row file and `sales.csv` under 1024 and 1025 MiB.

### The first boot after the first deployment: Redis did not start again (2026-12-19)

The first start of the instance after the first deployment left Redis down, and the next
deployment (`sha-5b40d5b…`, the upload fix) stopped while draining: the admission check could
not reach Redis, and starting the running release again failed on Redis's health. The backup
before the switch had been taken, verified and uploaded; nothing was switched.

- **Cause:** Redis ran with only `CHOWN`, `SETGID` and `SETUID`. The image's entrypoint, started
  as root, first runs `find . \! -user redis -exec chown redis` over `/data`, then drops to the
  redis user. On its first start `/data` is empty; Redis then creates `appendonlydir`, 0700, its
  own. At every later start root, without `CAP_DAC_READ_SEARCH`, cannot enter it: "find:
  ./appendonlydir: Permission denied", and the entrypoint exits. The first deployment and the
  smoke only ever started Redis on an empty volume (the smoke's Redis data was in tmpfs).
- **Fix:** Redis runs as the image's redis user, `999:1000`, from the start, with no capability:
  the entrypoint skips its root step. A new volume takes `/data`'s owner from the image; the
  host's existing volume is already the redis user's; `redis.conf` is readable through gid 1000.
- **The smoke:** Redis's data is in the production volume (removed with the run), and a new last
  step stops Redis, the API and the worker and starts them again on it, then checks health,
  admissions, readiness and the proxy.
- **On the host,** once: the running release still starts Redis as root, so before
  `deploy.ps1 -Mode recover` its folder is made enterable (`chmod 0755` on the volume's
  `appendonlydir`, in a session), then the release with the fix is deployed.
- `validate.sh` scans the Terraform code, not the plans `ops.ps1` saves (git-ignored
  `*.tfplan`): in a plan the accepted findings appear under paths the ignore file does not
  name, so a laptop that had run a plan failed the check.

**Verified** (locally, no AWS call):
- the failure reproduced with the pinned Redis image and the production flags on a Docker
  volume: the first start healthy, the second "find: ./appendonlydir: Permission denied", exited;
  as `999:1000` with no capability: healthy on a new volume, on the volume the old setup left
  (its data kept) and after restarts; on that old volume with `appendonlydir` at 0755, the old
  setup starts again (the host's repair);
- the smoke's new reboot step on the release's images: with the bundle as released, its four
  reboot checks fail on that same error; with the fix, all 48 checks pass and Redis reloads its
  append-only file;
- `validate.sh` (with `PYTHON=python` on Windows): every step passes, the 412 infrastructure
  tests, the fresh host's first deployment and the 14 backup permission checks included.

### The first CI run of the AWS files: a settings file git never had (2026-12-21)

The pull request to `main` ran the AWS checks in CI for the first time (CI runs on pull requests
to `main` and on `main`). Two jobs failed.

- **Cause:** `.gitignore`'s `env/` (for Python virtual environments) also matched
  `infrastructure/aws/env/`, so `acceptance.env`, the host's settings (no secret), was never
  committed. Everything built from the laptop's working tree had it: the releases, the
  deployments and every local check. A clean checkout did not: the host bundle image could not
  be built ("/infrastructure/aws/env": not found), and the production compose config, the
  infrastructure tests (100 errors) and the fresh host failed.
- **Fix:** `.gitignore` lets `infrastructure/aws/env/` through; `acceptance.env` is committed as
  the released bundles hold it. `.env` and `infrastructure/docker/.env.prodlike` stay ignored.
- **Also:** on Linux the Terraform container (root) leaves the provider cache root's, and
  `validate.sh`'s cleanup could not remove it ("Permission denied" after the summary; it did not
  change the result). A container now removes it.

**Verified** (locally, no AWS call), on a fresh clone in a Linux Docker-in-Docker container as
an unprivileged user, as on the CI runner:
- unchanged: the same three failures as CI and the cleanup's "Permission denied";
- with the fix: the host bundle image builds, every `validate.sh` step passes and nothing is
  left in `/tmp`;
- Trivy, as CI runs it: no fixable CRITICAL in the four images of `sha-51f28eb…`.
