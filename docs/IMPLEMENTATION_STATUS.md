# Implementation Status

Legend: ✅ done and verified · 🟡 in progress · ⬜ not started · ⏸ waiting for owner approval

| Phase | Status | Tests | Notes |
| ----- | ------ | ----- | ----- |
| 0. Architecture & project initialization | ✅ | Repo hygiene checks: `.env` ignored, secret scan clean, 36 relative doc links/anchors resolve, 12 Mermaid blocks (rendered with mermaid-cli in Phase 1 after fixing 3 syntax errors) | Structure, docs, ADRs, `.env.example`. Git was already initialized by the owner. No app code yet. |
| 1. Backend foundation | ✅ | 41 passed (unit 20, API 15, integration 6), 98% branch coverage; ruff + mypy strict clean | FastAPI factory, settings, JSON logging + redaction, request IDs, error contract, SQLAlchemy + Alembic baseline, `/health` `/ready`, dev/runtime Dockerfile, Compose (postgres, migrate, api), Makefile + dev.ps1 |
| 2. Authentication | ✅ | 108 passed (unit 57, API 45, integration 6), 99% branch coverage; ruff + mypy strict clean | `users` table (migration 0002), Argon2id + rehash, JWT (pinned HS256, 8 required claims), register/login/me, `CurrentUser` dependency, owner-scoping rule. 3 security issues found and fixed during the phase |
| 3. Dataset management | ✅ | 290 passed (unit 172, API 86, integration 32), 98% branch coverage; ruff + mypy strict clean | SeaweedFS chosen after research (ADR-005); `datasets` + immutable `dataset_versions` (migration 0003 + trigger); upload validation and sniffing; Arrow ingestion to Parquet; profiling; owner-scoped endpoints with cross-user tests; failure compensation; sample data |
| 4. Analytical engine | ⬜ | – | plan DSL, validator, compiler, sandboxed DuckDB |
| 5. Agent system | ⬜ | – | LangGraph state, orchestrator, agents, analyses API |
| 6. LLM integration | ⬜ | – | LLMProvider, Anthropic / OpenAI-compatible / fake, structured outputs, retries |
| 7. ML | ⬜ | – | pipelines, training, evaluation, MLflow tracking and registry, inference |
| 8. Langfuse | ⬜ | – | traces, spans, generations, scores, eval set |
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
- [ ] DuckDB analytical execution works
- [ ] Analysis API works
- [ ] Background worker works
- [ ] LangGraph workflow works
- [ ] LLM provider abstraction works
- [ ] ML pipeline works
- [ ] MLflow tracking works
- [ ] Model logging works
- [ ] Visualization works
- [ ] Reports work
- [ ] Langfuse traces work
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
