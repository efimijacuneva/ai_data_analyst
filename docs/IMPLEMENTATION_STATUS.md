# Implementation Status

Legend: ✅ done and verified · 🟡 in progress · ⬜ not started · ⏸ waiting for owner approval

| Phase | Status | Tests | Notes |
| ----- | ------ | ----- | ----- |
| 0. Architecture & project initialization | ✅ | Repo hygiene checks: `.env` ignored, secret scan clean, 36 relative doc links/anchors resolve, 12 Mermaid blocks (rendered with mermaid-cli in Phase 1 after fixing 3 syntax errors) | Structure, docs, ADRs, `.env.example`. Git was already initialized by the owner. No app code yet. |
| 1. Backend foundation | ✅ | 41 passed (unit 20, API 15, integration 6), 98% branch coverage; ruff + mypy strict clean | FastAPI factory, settings, JSON logging + redaction, request IDs, error contract, SQLAlchemy + Alembic baseline, `/health` `/ready`, dev/runtime Dockerfile, Compose (postgres, migrate, api), Makefile + dev.ps1 |
| 2. Authentication | ✅ | 108 passed (unit 57, API 45, integration 6), 99% branch coverage; ruff + mypy strict clean | `users` table (migration 0002), Argon2id + rehash, JWT (pinned HS256, 8 required claims), register/login/me, `CurrentUser` dependency, owner-scoping rule. 3 security issues found and fixed during the phase |
| 3. Dataset management | ✅ | 290 passed (unit 172, API 86, integration 32), 98% branch coverage; ruff + mypy strict clean | SeaweedFS chosen after research (ADR-005); `datasets` + immutable `dataset_versions` (migration 0003 + trigger); upload validation and sniffing; Arrow ingestion to Parquet; profiling; owner-scoped endpoints with cross-user tests; failure compensation; sample data |
| 4. Analytical engine | ✅ | 460 passed (unit 319, API 109, integration 32; +170 in Phase 4 incl. 300 property-generated cases), 98% branch coverage; ruff + mypy strict clean | AnalysisPlan DSL, schema-aware compiler (quoted identifiers, named params), sandboxed DuckDB over Arrow, result/time/memory limits, JSON-safe results, `POST /datasets/{id}/query`, smoke script. No migration needed |
| 5. Agent system | ✅ | 578 passed (unit 416, API 130, integration 32; +118 in Phase 5), 98% branch coverage; ruff + mypy strict clean | LangGraph workflow (9 nodes, pure routing, bounded repair loop), typed state, Planner protocol + deterministic planner, owner-bound typed tools, layered validation, AnalysisEngine-only execution, VisualizationSpec, ReportData, `POST /datasets/{id}/workflow`, architecture tests, smoke script. No migration |
| 6. LLM integration | ✅ | 809 passed (unit 645, API 132, integration 32; +231 in Phase 6), 98.6% branch coverage; ruff + mypy strict clean | LLMProvider (Anthropic, OpenAI-compatible, offline fake + demo responder), config-driven selection, strict structured output (`AnalysisPlan`, derived constrained-decoding schema), versioned prompts with delimited untrusted data, LLM intent routing (fail closed), bounded plan repair, grounded narrative with one regeneration and fact-only fallback, safe error mapping, bounded timeouts/retries, per-call usage records, opt-in real-provider smoke script. No migration |
| 7. ML | ✅ | 1128 passed (unit 930, API 166, integration 32; +319 in Phase 7), 99.0% branch coverage; ruff + mypy strict clean | Versioned MLPlan DSL + schema-aware validation, deterministic preparation with documented hard rules/warnings, allowlisted scikit-learn pipelines (preprocessing fitted on train only), seeded stratified 70/15/15 split, baseline + metric-based selection, test split used once, isolated training process (timeout kill, memory limit), MLflow server (Postgres + S3 emulator, proxied artifacts), skops artifacts with SHA-256 verification, owner-scoped `ml_models` (migration 0004, immutable), inference API, ML route in LangGraph, ML charts, ML report facts + grounded narrative, smoke script |
| 8. Langfuse | ✅ | 1224 passed (unit 1023, API 169, integration 32; +96 in Phase 8), 99.0% branch coverage; ruff + mypy strict clean | Provider-neutral `Tracer`/`WorkflowTrace` interface (no-op default) with one Langfuse adapter (SDK 4.15.6); one trace per workflow (id from `workflow_id`); node observations (span/guardrail/tool) and LLM generations reusing `LLMCallRecord` via a recorder listener; planner repair and grounding regeneration as `retry_kind`; error categories; MLflow run/experiment/model ids on the trace; allowlisted metadata only, SDK mask, own tracer provider; never fatal (guarded, background export, bounded shutdown); optional self-hosted Langfuse 4.46.0 profile with its own Postgres, secrets from `.env` only, UI on 127.0.0.1. No migration. Evaluation scores and the eval set are not implemented yet |
| 9. Background processing | ⬜ | – | Redis, Celery worker, retries, status tracking |
| 10. Frontend | ⬜ | – | React + Vite, nginx |
| 11. Testing & hardening | ⬜ | – | coverage gaps, rate limiting, security review |
| 12. AWS | ⏸ | – | requires owner approval before any cloud action |
| 13. CI/CD | ⬜ | – | GitHub Actions CI + CD (OIDC, ECR) |
| 14. Terraform | ⬜ | – | S3, ECR, IAM, EC2, CloudWatch, SSM |
| 15. Final end-to-end validation | ⬜ | – | Scenarios A/B/C, acceptance checklist |

## Acceptance checklist

- [x] Empty-folder initialization works (structure and docs created from an empty repo)
- [x] Git initialized (by the owner)
- [x] Backend starts
- [x] PostgreSQL works
- [x] Alembic migrations work
- [x] Authentication works
- [x] Authorization works (cross-user tests for every dataset endpoint; re-verified as new resources arrive)
- [x] Dataset upload works
- [ ] S3 integration works (S3 API verified against SeaweedFS; AWS S3 itself verified in Phase 12)
- [x] Dataset profiling works
- [x] DuckDB analytical execution works
- [ ] Analysis API works
- [ ] Background worker works
- [x] LangGraph workflow works (LLM routing/planning/narrative; deterministic mode kept)
- [x] LLM provider abstraction works (fake verified live; Anthropic/OpenAI-compatible verified through their SDKs over a mocked transport; a real-provider run is the owner's opt-in smoke test)
- [x] ML pipeline works (classification + regression, verified live on the sample data)
- [x] MLflow tracking works (local server: runs, nested candidate runs, params, metrics, tags)
- [x] Model logging works (MLflow model format, skops, stored in the S3 emulator, reloaded and hash-verified)
- [ ] Visualization works
- [ ] Reports work
- [x] Langfuse traces work (local self-hosted Langfuse 4.46.0: analysis and ML workflows traced, linked to MLflow, verified live)
- [ ] Frontend works
- [ ] Unit tests pass (passing so far; re-verified every phase)
- [ ] Integration tests pass
- [ ] API tests pass
- [ ] Docker Compose works (Phase 1 services verified; complete when all services exist)
- [ ] CI works
- [x] Docker image builds
- [ ] ECR configuration works
- [ ] AWS deployment is documented
- [ ] Terraform validates
- [ ] Security review completed
- [ ] Documentation complete
- [ ] End-to-end demo completed

## Phase log

### Phase 0: Architecture & project initialization (2026-09-24)

- Inspected the directory: empty apart from an existing `.git` (branch `main`, no commits, `origin` set).
- Local tooling found: Python 3.10.11 (project targets 3.12), Docker 28.1 + Compose v2.35
  (daemon not running at the time), no Node.js, `make`, `uv` or Terraform. This led to ADR-002
  (Docker as the reference runtime).
- Created: backend package skeleton, top-level folders with README notes, `.gitignore`,
  `.gitattributes`, `.editorconfig`, `.env.example`, README and all docs with Mermaid diagrams.
- Open decisions for the owner: ADR-015 (AWS topology, Phase 12), ADR-018 (uv, Phase 1),
  ADR-005 emulator image (Phase 3).

### Phase 1: Backend foundation (2026-09-24)

- ADR-018 (uv) approved by the owner; ADR-019 records the foundation conventions.
- Dependencies are locked in `backend/uv.lock` (resolved in a container, so no host installs).
  Notable versions: FastAPI 0.141, SQLAlchemy 2.0.54, Alembic 1.20, psycopg 3.3, pydantic 2.13, pytest 9.1, mypy 2.3, ruff 0.16.
- Verified on the running stack: `/health` 200; `/ready` 200, then 503 with Postgres stopped
  (standard error format, `request_id` correlated in logs), then 200 again after restart;
  `/docs` and `/openapi.json` served; CORS preflight for `http://localhost:5173`; the app DB is
  at revision `0001`; the `_test` and `mlflow` databases exist.
- Runtime image verified: 209 MB, runs as non-root `app` (uid 10001), no dev tools or tests
  inside, starts with `APP_ENV=production`, Docker HEALTHCHECK healthy.
- Fixed during the phase (root causes, not workarounds): Starlette deprecated `httpx` for its
  test client, so we switched to `httpx2`; set Alembic `path_separator = os`; renamed
  `backend/alembic` to `backend/migrations` (it shadowed the installed package); 3 Mermaid
  syntax errors found by rendering (all 12 diagrams now render with mermaid-cli).
- Local note: host port 8000 is used by another project on this machine, so the local `.env`
  sets `API_PORT=8001`.

### Phase 2: Authentication and authorization (2026-09-24)

- New dependencies: `pwdlib[argon2]` 0.3.1, `pyjwt` 2.15, `email-validator` 2.3.
- Migration `0002` creates `users` (UUID PK, unique lower-case email enforced by CHECK,
  Argon2id hash, `is_active`, timestamps). Applied to the app DB and checked with `\d users`.
- Endpoints: `POST /api/v1/auth/register` (201), `POST /api/v1/auth/login` (200),
  `GET /api/v1/auth/me` (200). All documented in OpenAPI with the bearer security scheme.
- Verified live: register 201, duplicate (different case) 409, weak password 422, wrong
  password 401 with `WWW-Authenticate: Bearer`, login returns a token with all 8 claims, `/me`
  200 with the token and 401 without or with a tampered one, stored hash `$argon2id$v=19$m=65536,t=3,p=4$`.
  No email, password, token or hash in the API logs.
- Found and fixed during the phase (all covered by regression tests):
  1. Settings validation errors echoed the offending value (for example a too-short JWT
     secret), so `hide_input_in_errors=True` was added.
  2. A concurrent duplicate registration hit the unique constraint during *flush* (outside the
     handler) and would have returned 500. It now returns 409.
  3. Database error text carried row values (email, hash): `hide_parameters=True`, plus
     scrubbing of PostgreSQL `DETAIL:` lines in log formatters.
- Test isolation changed to truncate-before-each-test (see testing.md) now that tables exist.
- Not yet possible: cross-user authorization tests (no owned resources until Phase 3).

### Phase 3: Dataset management, storage, ingestion and profiling (2026-09-24/25)

- **Emulator research before implementation** (ADR-005): MinIO community archived (Apr 2026),
  LocalStack needs an account token (since 2026.03), RustFS still alpha, Garage AGPL with manual
  setup. **SeaweedFS 4.47** chosen, and a throwaway spike verified the S3 operations we need,
  multipart, presigned GET, rejection of wrong secrets, and anonymous 403.
- New dependencies: boto3 1.43, pyarrow 25.0.1, openpyxl 3.1.5, defusedxml 0.7.1,
  python-multipart 0.0.32; dev: boto3-stubs[s3], types-openpyxl.
- Migration `0003`: `datasets`, `dataset_versions` (7 check constraints, unique
  `(dataset_id, version_number)`, cascading FKs, `(owner_id, created_at)` index) and the
  immutability trigger. The app DB is at `0003`.
- Compose: `s3` (SeaweedFS, credentials mandatory, healthcheck `/healthz`) and the one-shot
  `storage-init`. `.env` got locally generated emulator credentials (not printed).
- Verified live (smoke test through the API): the 3 sample files uploaded and profiled
  (duplicates, ID/date/target columns detected); an XLSX version 2 on a CSV dataset; the intruder
  got 404 on every endpoint (owner data intact); PNG/Latin-1/ragged/header-only/.exe/fake-xlsx
  uploads rejected with the right codes; the traversal filename stored as `passwd.csv` only;
  52 MB gave 413; objects under `datasets/{id}/versions/{vid}/original/source.*` and `data.parquet`;
  anonymous S3 GET 403; delete removed all objects. No cell values, emails, passwords or tokens
  in the API logs.
- Found and fixed during the phase: see the Phase 3 review in [security.md](security.md). Also
  `created` is a reserved `LogRecord` attribute (bucket-init crash), and S3 retries made
  readiness slow when storage is down (now `S3_MAX_ATTEMPTS`).
- Also fixed: the Phase 2 curl example in api.md had lost its line continuations.

### Phase 4: Analytical engine (2026-09-25)

- New dependencies: `duckdb` 1.5.5 (runtime) and `hypothesis` 6.168.1 (dev, property tests).
  No new migration; the engine runs over the immutable Phase 3 versions.
- The sandbox behaviour was verified empirically before design (ADR-023): Arrow registration
  with external access disabled; file, network, extension, `COPY` and `ATTACH` refusal;
  configuration lock; interrupt. It showed that multi-statement strings run every statement and
  that `CREATE TABLE` is allowed in memory, which led to the single-SELECT check.
- Found during testing and fixed: DuckDB parses `PRAGMA version` as a SELECT (added a prefix
  check); memory-cap failure took ~28 s due to spilling (now `temp_directory=''`, ~0.2 s);
  dead code (`CompiledQuery.fetch_limit`, `DatasetSchema.contains_folded`) removed after the
  coverage review.
- Verified live with `scripts/smoke_analysis_engine.py` (run from the host with the system
  Python 3.10): revenue by category (Electronics first, 6 rows, SQL shown), 12 monthly rows for
  2024, 6 rejected plans with correct codes, the injected value matched 0 rows, and the intruder
  got 404. The API logs held no values, tokens or passwords; `columns_loaded: 1` confirms
  column pruning.
- `sample_data/` is mounted read-only into the `api` container for the engine tests; the
  `ANALYSIS_*` settings are passed through Compose.

### Phase 5: LangGraph agent orchestration (2026-09-25)

- New dependency: `langgraph` 1.2.12. Its transitive dependencies include `langchain-core`
  1.6 and the `langsmith` client (tracing pinned off). The resolver also moved `websockets`
  17.1 → 16.1.1 (a uvicorn extra) to satisfy LangGraph. No LLM provider packages.
- LangGraph was probed before design: Pydantic state and typed runtime context work; a raw
  dict input with unknown keys is accepted silently (so the workflow always validates state
  itself); checkpoint deserialization needs a type allowlist (added `checkpoint_serializer()`).
- Planner seam and tools as in ADR-024; `validate_plan` added to the analysis service so the
  validator reuses the engine's rules (no duplication).
- Verified live with `scripts/smoke_agent_workflow.py` from the host (no LLM key): revenue by
  category (plan, result, bar spec, key metrics, SQL provenance), a 24-month line chart, an
  unsupported question (422), a validator rejection that never reached the executor, and the
  intruder's 404. The API logs held no question text, values, tokens or passwords.
- Small Phase 4 message fix found by the smoke test: an aggregate sort error could end with
  "Available: ." when every output was invalid; it now says so explicitly.
- Reminder: Phase 4 had not been committed when Phase 5 started (last commit = Phase 3).

### Phase 6: LLM provider integration, structured planning, grounded reasoning (2026-09-25)

- New dependencies: `anthropic` 1.8.0 and `openai` 3.19.2 (official SDKs; both use `httpx2`,
  already present) plus two small transitive packages (`jiter`, `docstring-parser`).
  No MLflow, Redis, Celery, Langfuse, frontend or AWS packages. No migration.
- SDK behaviour probed before design: Anthropic 1.x `messages.create` has no sampling
  parameters and takes structured output via `output_config.format`; both SDKs retry only
  connection errors, 408/409/429 and 5xx (503 with `max_retries=2` → 3 requests, 401 → 1),
  honour `retry-after-ms`, and can be driven offline with `httpx2.MockTransport`.
- Found and fixed during the phase (all with tests): the schema deriver initially detected
  only self-recursion (a mutual cycle would have produced a recursive provider schema) and
  emitted `null` for a recursive field without an alternative; a truncated answer gave the
  repair prompt no feedback; the "no secret-named state field" rule and the log redaction
  (keys containing "token") conflicted with token-usage fields, resolved by Langfuse's
  `usage{input, output, total}` shape instead of weakening either rule.
- Verified live against the rebuilt stack (API on port 8001, `LLM_PROVIDER=fake`, no key):
  `smoke_agent_workflow.py` all checks passed (grounded narrative `source=llm`, validator
  rejection now `PLANNING_ATTEMPTS_EXHAUSTED` after one repair round, the executor never
  reached, cross-user 404); `smoke_llm_workflow.py` exits 2 without a real provider, 1 for a
  question the demo model cannot answer, 0 with `--allow-fake` on a demo question. The API logs
  held only call metadata (usage counts, prompt versions, status): no question text, prompt,
  completion, result value or token.
- Runtime image rebuilt (537 MB, uid 10001, no tests); starts key-less with
  `APP_ENV=production` and the fake provider; `LLM_PROVIDER=anthropic` without a key fails at
  startup with `requires LLM_API_KEY`. `alembic check`: no changes (head 0003).
- **Not done here (owner's opt-in):** a call to a real provider. Put `LLM_PROVIDER`,
  `LLM_MODEL` and `LLM_API_KEY` in the local `.env` and run `scripts/smoke_llm_workflow.py`.
- **Local `.env` note:** Phase 5's `.env.example` suggested `AGENT_PLANNER=deterministic` and
  `AGENT_MAX_PLANNING_ATTEMPTS=1`. If your `.env` still has them, the LLM path stays off; the
  new defaults are `llm` and `2` (see `.env.example`).

### Phase 7: ML engine, training, evaluation and MLflow (2026-09-26)

- New dependencies: `scikit-learn` 1.9.1, `mlflow-skinny` 3.16.1, `pandas` 3.0.6, `skops`
  0.16.0 (runtime); `pandas-stubs` (dev). Transitive: numpy 2.5.3, scipy 1.18.1, joblib,
  threadpoolctl, cloudpickle, and MLflow's client dependencies (databricks-sdk, google-auth,
  cryptography, gitpython, opentelemetry, protobuf, ...). No existing package version changed.
  No Redis, Celery, Langfuse, frontend or AWS packages.
- Migration `0004`: `ml_models` (owner, dataset, version, feature schema, metrics, evaluation,
  MLflow run id, artifact SHA-256), rows immutable by trigger. Applied locally; `alembic check`
  clean.
- Compose: new `mlflow` service (image `infrastructure/docker/mlflow/Dockerfile`: official
  `ghcr.io/mlflow/mlflow:v3.16.1` + pinned psycopg2-binary 2.9.13 and boto3 1.43.102, non-root),
  backend store = the existing `mlflow` Postgres database, artifacts = `s3://$AWS_S3_BUCKET/mlflow/`
  in SeaweedFS, proxied by the server; UI on `127.0.0.1:${MLFLOW_PORT:-5000}`.
- Probed before design: `mlflow-skinny` works against a SQLite store (the file store is refused
  by 3.16); `save_model` shells out to `uv export` unless requirements are explicit; skops needs
  an explicit trusted-types list; `RLIMIT_DATA` must follow the loading of native libraries;
  sklearn reports undefined metrics with warnings; pandas 3 returns `StringDtype` for Arrow strings.
- Found and fixed during the phase: OpenBLAS thread start-up failing under the memory limit on
  a 20-CPU host (thread pools capped before the limit); joblib/loky refusing parallelism in the
  daemonic training process (threading backend); `after_orchestrator` still hard-coded the
  analysis route (an `ml` route would have ended in `handle_failure` without an error code;
  caught by a test); a PyJWT typing change triggered by the new `cryptography` dependency;
  MLflow's default-on usage telemetry (disabled in both images via `MLFLOW_DISABLE_TELEMETRY` /
  `DO_NOT_TRACK`; before that, development runs created `backend/.config/mlflow/telemetry.json`,
  now removed).
- Verified live (API on port 8001, `LLM_PROVIDER=fake`, no key): `smoke_ml_workflow.py` all
  checks passed (classifier and regressor trained in the isolated process in ~13 s with three
  candidates; predictions deterministic; the workflow's "predict churn" ran
  `ml_planner → ml_validator → ml_trainer → … → grounded narrative`; unknown column, class-name
  injection, wrong prediction schema and cross-user access all rejected; the analysis route
  unchanged). `smoke_analysis_engine.py`, `smoke_agent_workflow.py` and
  `smoke_llm_workflow.py --allow-fake` still pass. MLflow REST shows 6 parent runs with 18
  nested candidate runs, the `ada.*` lineage tags and `model.skops` artifacts in SeaweedFS.
  API/MLflow logs held no feature values, predictions, tokens or questions.
- Runtime image rebuilt: 946 MB (537 MB in Phase 6; scikit-learn/SciPy/pandas/MLflow),
  uid 10001, no tests; starts key-less in production mode with ML reported as disabled
  (no `MLFLOW_TRACKING_URI`).
- Local note: the API needs `docker compose up -d mlflow` (or the whole stack) for training
  and prediction; without it the ML endpoints answer 503 and everything else works.

### Phase 8: Langfuse LLM & agent observability (2026-09-26)

- New dependency: `langfuse` 4.15.6 (`>=4.15,<5`, the current OpenTelemetry-based SDK).
  Transitive: the OpenTelemetry OTLP/HTTP exporter packages 1.45.0, googleapis-common-protos,
  backoff, wrapt. No existing package version changed. No migration (the trace id is derived
  from the workflow id, so nothing new is stored).
- Code: `app/observability/` (`base.py` interface and no-op, `redaction.py`, `errors.py`,
  `langfuse_tracer.py`, `factory.py`), `app/agents/observation.py` (guarded helpers). Wired
  through the existing seams only: `LLMCallRecorder` got an optional listener and a
  `started` notification; the node wrapper calls two helpers; `AnalysisWorkflow.run` opens and
  closes the trace; `create_app` builds the tracer and shuts it down. Graph topology and
  business logic unchanged.
- Compose: optional `observability` profile (`langfuse-web`, `langfuse-worker` 4.46.0,
  ClickHouse 25.12, Redis 7.4, digest-pinned MinIO, own Postgres 17, `langfuse-config-check`);
  telemetry off; only the UI published, on `127.0.0.1:${LANGFUSE_PORT:-3000}`. The default
  stack is unchanged. `.env.example`: `LANGFUSE_ENABLED`, keys, sample rate, timeout, and the
  profile's secrets (empty); the old `LANGFUSE_HOST` became `LANGFUSE_BASE_URL`.
- Probed before design: `start_observation(as_type="event")` opens a separate trace (so events
  use `create_event`); float metadata arrives as strings; clients with the same public key
  share one pipeline; server v4 runs "events-only" (legacy `/api/public/traces` 404, reads via
  `/api/public/v2/observations`); `${VAR:?}` in Compose breaks every profile, not only the
  one that uses it.
- Found and fixed during the phase: a non-fatal node error code overwritten on span end;
  the lifespan's tracer shutdown was unguarded (a failing backend broke app shutdown);
  `service.name` was `unknown_service` on the server (now set via the OTel resource).
- Verified live (API on port 8001, `LLM_PROVIDER=fake`, no LLM key; local Langfuse with
  throwaway keys, since removed): `smoke_agent_workflow.py` and `smoke_ml_workflow.py` passed
  all checks with tracing on; 8 workflows produced 8 traces; the ML trace has the expected
  hierarchy (agent root, spans, `llm.route`/`llm.ml_plan`/`llm.report` generations with model
  and usage, `ml_validator` guardrail, `ml_trainer` tool, `grounding` and `workflow.result`
  events) and its `mlflow_run_id` is a FINISHED MLflow run whose `ada.workflow_id` tag equals
  the trace's workflow id. Stored observations: no input/output, no question, prompt,
  completion, data value, email, token or key. API and Langfuse logs: same result.
- Runtime image rebuilt: 955 MB (946 MB in Phase 7), uid 10001, no tests; starts in production
  mode without Langfuse credentials (`observability: disabled`; with `LANGFUSE_ENABLED=true`
  but no keys: `observability_disabled`, reason `incomplete_configuration`).
- Not in this phase: Langfuse evaluation scores and the evaluation set (the metadata they
  need is now in every trace), prompt management in Langfuse, Redis/Celery (Phase 9).
