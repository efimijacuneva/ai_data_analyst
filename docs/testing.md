# Testing Strategy

> **Status:** the harness covers every implemented component; current counts are in
> section 4 and [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).

## 1. Principles

- **Tests verify real behaviour.** Integration tests run against real PostgreSQL, real
  DuckDB and a real S3-compatible store. Mocks are used only at true external boundaries (the
  LLM API; AWS in unit tests).
- **Deterministic.** The `fake` LLM provider returns scripted structured outputs, and random
  seeds are fixed. The suite never needs network access or API keys. The Anthropic and
  OpenAI-compatible providers are tested by running the **real SDK clients** over an in-memory
  `httpx2.MockTransport` (no network, an obviously fake key), so request shape, response
  parsing, SDK retries and error classes are exercised without a provider.
- **Failures are fixed, not hidden.** Tests are never deleted, weakened or skipped to go green.

## 2. Test layers

| Layer | Location | Needs | Examples |
|---|---|---|---|
| Unit | `backend/tests/unit/` | nothing | plan validation, SQL compiler, profiling stats, target detection, grounding check, config parsing, password hashing |
| Integration | `backend/tests/integration/` | Postgres, S3 emulator | repositories + migrations, the jobs state machine and trigger, concurrent claims, the job runner and reconciliation, upload to storage |
| API | `backend/tests/api/` | Postgres (via the app) | HTTP contracts, status codes, error format, auth failures, cross-user authorization (404) |
| Agent / LLM | `backend/tests/unit/test_agent_*.py`, `test_llm_*.py`, `test_grounding.py` | fake LLM provider, mocked HTTP transport | intent routing, planning and bounded repair, provider errors, structured-output parsing, schema derivation, grounding and fallback, prompt injection, architecture invariants |
| Observability | `backend/tests/unit/test_observability_*.py`, `backend/tests/api/test_observability_api.py` | the real Langfuse SDK exporting into memory; a local stand-in HTTP server for failures | trace structure, node and LLM observations, retries, MLflow link, privacy of the exported payload, failure isolation, architecture rules |
| Background jobs | `backend/tests/unit/test_job_*.py`, `test_agent_job_hooks.py`, `backend/tests/integration/test_job*.py`, `backend/tests/api/test_jobs_api.py` | Postgres + S3 emulator (or in-memory storage); kombu's in-memory broker; no Redis | state machine, owner scoping, claims under concurrency, duplicate delivery, retries, cancellation, time limits, recovery, task payloads, architecture rules |
| ML | `backend/tests/unit/test_ml_*.py`, `test_agent_ml.py`, `backend/tests/api/test_ml_models.py` | nothing / Postgres + S3 emulator; MLflow via a temporary SQLite store or an in-memory fake | plan validation, preparation rules, deterministic training, no leakage (preprocessing fitted on train only), metrics, isolation limits, MLflow run/params/metrics/tags/artifacts, pickle-free loading, ownership |
| Frontend | `frontend/src/**/*.test.ts(x)` | Node (in Docker); `fetch` mocked at the network boundary | API client and error mapping, token store, auth flow and protected routes, upload with progress, job submission, polling, cancellation, results, failures, `503 JOB_RESULT_UNAVAILABLE`, chart adapter and fallbacks, history, models and predictions, the Markdown report and its download |
| E2E smoke | `scripts/smoke_*.py` | full compose stack (api, worker, redis, mlflow) | analysis and ML jobs end to end, queueing, cancellation, cross-user denial |
| Browser smoke | `frontend/e2e/smoke.mjs` | full compose stack incl. `frontend`; the Playwright container | register, log in, upload, analysis and prediction jobs, both Markdown reports downloaded and checked, model prediction, cancellation, history, logout; fails on page errors, console errors and CSP violations |

Required scenarios (from the project brief): successful upload, invalid file, empty dataset,
malformed data, missing values, duplicate rows, analytical question, missing dataset,
authentication failure, authorization failure, worker failure, ML training, model logging,
report generation.

## 3. Tooling

- `pytest` (warnings are errors), `pytest-cov` with branch coverage, FastAPI `TestClient` (backed by `httpx2`)
- Real PostgreSQL for integration tests: the `${POSTGRES_DB}_test` database, created by
  `infrastructure/docker/postgres/init/01-create-databases.sh`. The fixture refuses any
  database whose name does not end in `_test`.
- Isolation between database tests: migrations are applied once per session, and every
  application table is `TRUNCATE`d before each test. Wrapping tests in rolled-back
  transactions does not work here, because the TestClient runs sync endpoints in a thread
  pool, each with its own connection.
- Real object storage for integration tests: the `${AWS_S3_BUCKET}-test` bucket on the local
  SeaweedFS, emptied before each storage test. The fixture refuses names not ending in `-test`.
- Sample datasets for engine tests: `sample_data/` is mounted read-only into the `api`
  container (`SAMPLE_DATA_DIR`); the fixture fails loudly if it is missing.
- **Property-based tests** (Hypothesis, dev dependency) cover the compiler/sandbox boundary;
  the example database (`.hypothesis/`) is git-ignored.
- **Environment isolation:** an autouse fixture removes every settings variable before each test
  (pydantic-settings reads the environment even in `model_validate`), so results never depend
  on the machine. Infrastructure coordinates are captured once at import time.
- `ruff check`, `ruff format --check`, and `mypy` in strict mode on `app/`, `migrations/` and `tests/`
- The same commands run locally (in Docker) and in CI ([.github/workflows/ci.yml](../.github/workflows/ci.yml):
  backend checks, the full suite, `alembic check` and the evaluation through Compose; the
  frontend check stage; the runtime image builds)
- Frontend: Vitest with jsdom and Testing Library, `tsc` (strict), ESLint (including the security rules) and Prettier, all run by `npm run check` inside the image build (`docker build --target check frontend`)

## 4. Running the tests

```bash
make test          # or: .\scripts\dev.ps1 test   (starts Postgres + migrations if needed)
make test-unit     # no database needed
make check         # lint + typecheck + tests (backend and frontend)
make frontend-check  # frontend only: format check, lint, typecheck, unit tests
```

These run `docker compose run --rm api pytest --cov` inside the dev image. `TEST_DATABASE_URL`
is injected by Compose.

Current suite: **1909 tests** (unit 1524, API 263, integration 122), 99% branch coverage; the
frontend has 96; the infrastructure has 182 (`infrastructure/aws/tests`, run by
`infrastructure/aws/validate.sh`: the host scripts on a fake host that starts empty, with
failure injection; the boot order; the backup uploader and policy check; the leftovers and
teardown tools; the A0-A9 evaluation against complete and corrupted evidence), plus the
fresh-host run and 14 permission checks under real Linux users (section "The AWS preparation,
its review, and what the tests show"). The infrastructure review added one backend test: a
model load is logged with its duration, a cached model is not loaded again.

**The AWS preparation** added 16 backend tests (unit 5, API 3, integration 8): the bounded
in-process counters and their sweep; the answer received into one buffer (`tracemalloc`: peak
under 2.2 times a 32 MiB answer); `admission_status` against the real Redis (status, drained,
open and its timeout, legacy cleanup); a workbook's `MemoryError` not reported as malformed;
a child that dies under an upload or query limit answering 422, and without a limit 500.

**Production safety fixes** (the second independent review of admission, isolation, rate
limits, backups and the web session) added 24 backend and 6 frontend tests. The real Redis
(`test_admission_redis.py`, 13): each kind's state is one hash with no expiry and the
previous version's set holds `v2:` copies that expire; a missing state pauses only that kind
for one lease; state written by another server pauses admissions while a surviving lease is
renewed and kept; after the state is lost or rolled back, the old step's child is gone before
anything new is admitted, which happens only after the pause; holders of the previous
version and of this one see each other (the previous version's script, kept in the test).
Admission (`test_admission.py`, +2): at most the allowed store calls in flight, the others
refused at once and nothing admitted; a grant that arrives after its caller gave up is
returned. Child processes (`test_isolation.py`, +6): a child that stops half-way through its
answer is killed and reaped on a time limit, a revoked slot and a cancelled job, within the
usual bounds and without a stuck reader thread; an answer over its cap is refused unread; a
large answer arrives whole; a memory limit counts from the child's starting size. Memory
limits through the API (`test_child_memory_limits.py`, 3): an upload and a query over their
limits answer 422, store nothing and leave no child; the same upload passes without a limit.
Model loads (`test_ml_models.py`, +2): loads beyond `ML_MAX_MODEL_LOADS` wait for a free place;
stuck loads keep their places, no further replacement starts, and their late results are
verified and cached. A training answer over its cap is `ML_MODEL_TOO_LARGE`. Rate limits
(`test_rate_limits.py`, +5; `test_abuse_protection.py`, +1): only shared stores are guarded;
while the store hangs, limits hold in the process and cost one 0.25 s wait; after the breaker
one call checks and the store takes over again; calls in flight are bounded; the usage limit
refuses within a second and asks again next time; over HTTP, logins stay fast and throttled
while Redis hangs. Frontend (`session.test.tsx`, +6): an earlier login that answers last or
first, a logout before the login answers and while the account loads, a failed `/auth/me`
(no session kept, nothing to restore), and the login page following its latest submission.
The database verification checks 56 things ([database.md](database.md#9-verification)).

**Admission and recovery** (fail-closed admission, heavy steps in killable child processes,
the database recovery path, the web session) added 47 backend and 7 frontend tests; the
timings are exact where they matter (a clock that only moves when the code waits) and the
child processes are real. Admission (`test_admission.py`, 35 in all): without Redis nothing is
admitted (a refused connection to a real Redis client; a request gives up after 5 s, a job
after its whole wait; a process cut off from the store never runs beside the holder), a
reply lost after the slot was taken neither leaks nor doubles it, a job cancelled before it
waits never asks for a slot and one cancelled while it was granted gives it back; renewal
every third of a lease, a lost lease revoked at once, unconfirmed renewals revoked exactly a
third of a lease before it can run out, a recovered renewal extending it, an unexpected error
counted as unconfirmed, a step still running at expiry reported as overdue, a revoked permit
starting no step, a failure after revocation answering `SERVER_BUSY` while a cancellation
stays one, every slot logging its wait and how long it was held, the renewer running in the
caller's log context, and store calls that hang (a renewal that never answers still revoked
on time, an acquisition that never answers counted as unreachable after the request's 5 s,
slow failures not stretching those 5 s). Child processes (`test_isolation.py`, 14): results, coded errors
rebuilt as the same exception, other errors as their type name only, memory errors, crashes
and unpicklable answers reaped, a time limit, a revoked slot killing the child before another
process can take the slot (lease lost; Redis unreachable or not answering, where the other
process gets it only after the lease ran out), a cancelled job and a failing stop check killing the child, a
child dying with the process that started it (SIGKILL of a real parent process: the fork
server and the child are gone), and no DuckDB among the preloaded modules. The real Redis
(`test_admission_redis.py`, +4): admissions pause for one lease without the marker; after a
data loss the old step's child is gone before anything new is admitted, which happens only
after the pause; a holder cut off from Redis stops before its lease runs out on Redis's clock;
a short outage is ridden out. Settings (`test_config.py`, +6): the Redis store is the default
and needs a Redis broker; production refuses switched-off admission, the memory store and
inline steps; development may choose them. Model cache (`test_ml_models.py`, +1, and the
concurrency tests now release the downloads only once every waiter is counted, not after a
sleep): a stuck download's waiters answer 503 without downloading, one replacement starts
after the bound, and a request during it waits. The training runner tests read a Parquet file
as the service writes it. Frontend (`session.test.tsx`, 7): a 401 ends only the session its
request was sent with (after logging out and in again, without a session, for uploads too),
several 401s end a session once, a logout is not undone by a late answer, and logging out and
in while an old page load is open keeps the new session; the flaky login test now waits for
the list request instead of assuming it was sent (20 repeated runs passed). The database
verification checks 48 things ([database.md](database.md#9-verification)).

**Production hardening** added 58 tests. Admission control: a kind of operation runs at most
its slots at once (threads), kinds are independent, a full kind answers `SERVER_BUSY` after the
wait, a waiting request gets the slot when it frees, one slot per thread, a failure returns the
slot, a crashed holder's lease runs out, holders renew, a job waits longer and stops when
cancelled, an unreachable Redis falls back to per-process slots (that behaviour and its test
were removed later: see above), the settings and their validation (`test_admission.py`, 15); against the real Redis (database 15): two processes share
the slots, 20 simultaneous attempts never exceed the capacity, a crashed holder's slot frees
itself, renewal keeps a slot, slots are anonymous and expire (`test_admission_redis.py`, 5);
through the API and the runner: busy training, upload and query answer `503 SERVER_BUSY` with
`Retry-After` and change nothing, an invalid plan is rejected before taking a slot, three
overlapping trainings run one at a time, a failed training returns its slot, a job that gets no
slot in time fails `SERVER_BUSY`, a job cancelled while waiting ends cancelled
(`test_admission_api.py`, 8). Spreadsheet types: one kind of cell keeps its type, whole numbers
with decimals and dates with datetimes combine, every other mix (a number among dates, a flag
among numbers, times and datetimes, error cells, integers too large for int64) is exact text,
and a real workbook with a 0 in a date column, formulas and booleans (`test_ingestion.py`, +23;
the chunked reader, +1). Model cache: six concurrent requests share one download and integrity
check with the cache on and off, a failed load reaches every waiter and is not kept, two models
loading at once respect the capacity (`test_ml_models.py`, +4). Settings: migrations use
`MIGRATION_DATABASE_URL` when set (`test_config.py`, +1). The frontend has 83 tests (a
`SERVER_BUSY` message with the retry hint). The production database design is verified
separately by `scripts/verify_database_setup.py` ([database.md](database.md#9-verification)).

**Memory for a small server** added 15 tests: spreadsheets read in chunks give exactly the
columns of one pass over all rows, checked against the previous implementation as an oracle
over generated sheets (mixed and ragged rows, blanks, type changes between chunks, integers too
large for int64, row limits, chunk sizes from 1 cell), plus the cases that needed care: whole
numbers next to decimals stay "1" in a column that turns into text, a date before a datetime
keeps the time, a column first seen in a later chunk, and a real workbook read in one-cell
chunks; Python objects stay bounded by the chunk (`test_ingestion_streaming.py`, 14). The model
cache's capacity comes from `ML_MODEL_CACHE_SIZE`, and 0 loads and verifies the model on every
request (`test_ml_models.py`, +1; the default of 8 in `test_config.py`). The production-like
memory benchmark is described in section 6.

**Markdown report export** added 16 frontend tests (82 in 8 files; no backend change): the
report's content, the summary labels (grounded only for model text that passed the check),
results with no key numbers, no rows, missing values and a cut-off top-N, the bound values,
escaping of hostile questions, dataset names, summaries, warnings, cell values and SQL with
backticks, Macedonian text in the file and its name, a prediction report with and without a
confusion matrix, no internal ids or LLM records, file names (`report.test.ts`, 13); the UTF-8
download through a temporary link (`download.test.ts`, 1); the button above a finished result,
and none for a failed or cancelled job (`job.test.tsx`, 2). The browser smoke test downloads
both reports and checks their names and content.

**Cleanup after the real-model evaluation** added 11 tests: a routing call over the daily LLM
limit reports `LLM_USAGE_LIMIT_EXCEEDED` (429) while malformed, wrong-structure and refused
routing answers still fail closed and provider errors keep their codes (`test_agent_llm.py`, 5),
and through the worker the job fails with that code, no request is sent and nothing is retried
(`test_abuse_protection.py`, 1); every word the ML report prompt bans is one the ML-mode check
rejects (`test_agent_llm.py`, 1); the paced provider measures each call's real wait and a
recorded latency leaves it out, while latencies without one wait per call stay as measured
(`test_evaluation_paced.py`, 3); a rejected plan is not described in the score's reasons
(`test_evaluation.py`, 1).

**Schema sent once** added 6 tests: the planner's real request carries its JSON schema exactly
once in schema mode, in plain JSON mode (appended to the system message) and with Anthropic
(`test_llm_providers.py`, 3); field limits are still enforced although the prompt no longer
states them (`test_llm_core.py`, 2); the planner prompts do not repeat the schema
(`test_agent_llm.py`, 1).

**Null for "nothing", prompts v4** added 10 tests: a plan with `null` for every empty list and
no `reason` (the real model's most frequent unusable answer) is accepted at once; a wrong type,
a `null` required list and a left-out field that does not allow `null` are still rejected; plans
sent to the API are not normalized (`test_llm_core.py`, 7); in the workflow such a plan needs one
planning call; every word the report prompt bans is one the grounding check rejects, and the
retry messages use none (`test_agent_llm.py`, 3).

**Findings of the real-model run** added 13 tests: a conditional count matches a count over
filtered rows (both real-model patterns), a different rule or a per-group conditional count still
fails (`test_evaluation.py`, 4); records keep the plan that ran, its SQL without values, an ML
plan, and rejected planning attempts as paths and rule codes only, with invented keys replaced
and no answer text (`test_evaluation_paced.py`, 9). The property test that groups by a hostile
column no longer names its count `n`, which a column named `N` legitimately collides with
(output names are case-insensitive).

**Requests too large for the provider's tier** added 7 tests (`test_evaluation_paced.py`): only
an HTTP 413 counts as too large; such a case is stored unscored and the run goes on, and resuming
skips it; records written before the `outcome` field still load; the comparison lists such cases
apart while their calls count in the usage.

**Groq JSON refusals and the correlation check** added 13 tests: an answer the service rejected
as invalid JSON is a repairable malformed answer, and a rejected request keeps only its status
and an identifier-like error code (`test_llm_providers.py`, 6); the evaluation names a failed
call's cause and repairs and scores such an answer (`test_evaluation_paced.py`, 2); a
correlation's two columns match in either order, and a wrong column still fails
(`test_evaluation.py`, 5).

**Paced real-model evaluation** added 36 tests (`test_evaluation_paced.py`, the fake provider
and a fake clock: nothing waits and no model is called): pacing, the daily budget, the ledger,
resuming, interruptions, the dry run, the command line and the comparison report (section 5).

**Shares, growth and correlation** added 92 tests: the engine (`test_analysis_measures.py`:
exact SQL and bound parameters for conditional aggregation, every measure and the correlation
with its pair count; every validation rule; real DuckDB results for zero, missing and negative
baselines, empty conditional aggregates, constant columns and single pairs; property-based
comparisons with plain Python for growth, ratio, difference and correlation), the agent layer
(`test_agent_analysis_notes.py`: labels, the strength scale, notes, key metrics, charts, and the
narrow grounding exception end to end), the API on the sample data (Electronics share, 2024 →
2025 growth and tenure/charges correlation recomputed from the CSVs; growth per region and an
invalid measure through `/query`), the evaluator's ground truth, and a regression for a crash
of the fact-only writer on a null key metric. The frontend has 66 tests (percent formatting).

**Cleanup** added 7: settings validate without the LLM key, the factory and a worker refuse a
real provider without it, the API starts without it; the API documentation is off in
production unless enabled (`test_openapi_and_cors.py`).

**Hardening** added 77 tests (71 in three new files; 6 more are existing architecture tests
that now also cover the new modules): counters, rate limits, the client address behind proxies, the
login throttle and the per-user LLM limit (`test_rate_limits.py`, 31, no Redis); the same end to
end over HTTP (`test_abuse_protection.py`, 20: brute force, spoofed `X-Forwarded-For`,
registration, upload and submission budgets, unfinished-job and dataset quotas, bounded
offsets, cache headers, the LLM limit at submission and in the worker); and the evaluator
(`test_evaluation.py`, 20). The frontend has 65 tests (429 messages by code, with the wait).

**Unusable model answers** added 32 tests (`test_agent_narrative.py`, `test_llm_core.py`,
`test_agent_plan_rules.py`): a summary with the wrong structure is regenerated once and can
succeed; a persistently unusable one falls back with a warning naming the cause; mixed
structure/grounding failures report the last cause; rejected answers are recorded by path and
code only (an invented key and its value never reach the stored result); one neutral
`LLM_SCHEMA_MISMATCH` code with task-specific wording; and the missing-group note when the
planner, not the rule, wrote the filter. The frontend has 61 tests (a failure title for
unusable model answers).

**Answer rules and readable narratives** added 31 tests: the top-N missing-group rule
(`test_agent_plan_rules.py`, incl. the fallback when the adjusted plan would not validate),
an end-to-end regression on `sales.csv` (`test_top_region_is_never_the_missing_region`: the 66
rows without a region have the highest average, and the answer must still be a region), fact
tidying and rounded-number grounding (`test_grounding.py`), and the prompt rules.

**Frontend:** 60 tests in 6 files: the API client, token store and error mapping (17), the
chart adapter and fallbacks (10), authentication and protected routes (8), datasets, upload and
profile (8), job submission, polling, cancellation, results and failures including
`503 JOB_RESULT_UNAVAILABLE` (11), job history and models (6). They render the real pages and
mock only `fetch`, asserting on the exact requests (method, path, query, body, `Authorization`).
The browser smoke test (`frontend/e2e/smoke.mjs`, command in
[frontend/README.md](../frontend/README.md)) drives the same flows in Chromium against the
running stack.

**Background jobs** added 189 tests (170 in new files; the rest are extended parametrised
cases and architecture tests that now cover the new modules). None needs Redis: Celery is
exercised on kombu's in-memory broker, and API tests replace the broker and worker with an
inline queue that runs each job through the **real** `JobRunner` right after submission
(`tests/job_fakes.py`), so the full path API → job row → runner → workflow → outcome is tested.

- `test_jobs_repository.py` (26, Postgres): creation and ownership, the full happy path with
  every timestamp, **eight concurrent workers claiming one job (exactly one wins)**, a cancel
  request racing a success (never reported as success), release for retry and re-claim,
  conditional updates in the wrong state, the transition table, the trigger refusing invalid
  transitions and changes to owner/workflow/type/version/creation time, immutable finished
  jobs, check constraints, unique workflow ids, cascade on dataset deletion, one model per
  workflow.
- `test_job_runner.py` (23, Postgres + S3): an analysis and an ML job end to end (MLflow tag
  and model reference), **duplicate and concurrent redelivery (one workflow, one MLflow
  run)**, wrong task / unknown job, a transient provider failure retried with the same
  workflow id and one Langfuse trace, bounded retries, permanent failures not retried, no
  retry after training, storage and database outages, missing input, crashes outside the
  graph, unstorable results, the job type restricting the route, cancellation while queued
  and while running, the soft time limit, late results discarded, failed state writes, lost
  retry messages.
- `test_job_edges.py` (12): races with cancellation and reconciliation, storage failures while
  storing failure details, deleted job rows mid-run, explicit/missing versions, shutdown
  with a failing tracer, broker configuration.
- `test_jobs_reconcile.py` (8): the sweep (timed out, expired, republished, untouched jobs),
  no broker, a restarted worker failing its lost jobs, the worker start/shutdown hooks, the
  reconcile command, the Celery entrypoint.
- `test_jobs_api.py` (34, HTTP): fast submission without running anything, the pinned version,
  ML job availability, queue not configured, strict bodies (no task names, owner or workflow
  ids), authentication, 404s creating nothing, storage down at submission, compensation of a
  failed insert, **a broker outage leaving a durable job that a later read publishes**, queue
  timeout and hard-limit recovery on read, listing filters and pagination, results before and
  after completion, a lost result document, cancellation (queued, running, finished,
  idempotent), **cross-user isolation for every endpoint**, dataset deletion, no question or
  secret in responses, logs or rows, publishing after the response.
- `test_job_tasks.py` (25): Celery configuration (JSON only, acks late, prefetch 1, threads
  pool, no result backend, one exchange per queue), **the raw message on the wire is the job
  id only and reaches one queue**, an unreachable broker fails fast without leaking the URL,
  the task wrapper (delivery metadata, malformed payloads, retries, bounded infrastructure
  retries, unpublishable retries, failing reconciliation), exactly two registered tasks.
- `test_job_architecture.py` (28): the API never imports workflow/worker code, only the queue
  publishes, only the tasks module registers tasks, tasks hold no business logic, the runner
  reaches analysis/ML only through the workflow, no dynamic dispatch in the worker, user
  input is a closed enum, the payload is the job id, no content columns, no internal
  references in the API, `PYTHONPATH` for training processes.
- `test_agent_job_hooks.py` (14): the stop check before the first node and mid-run (recorded
  once, terminal nodes always run), a broken check never stops the workflow, route
  restriction, caller-supplied workflow ids, outcomes, job settings validation.
- Converted: `test_agent_workflow.py` and the ML and observability API tests now submit jobs
  and read results instead of calling the removed synchronous endpoint (same assertions on
  plans, results, narratives, failures and privacy).

Live checks (not part of the suite): `scripts/smoke_jobs.py`, `smoke_agent_workflow.py` and
`smoke_ml_workflow.py` against the running stack, plus duplicate messages, `SIGKILL` of the
worker mid-job and a Redis outage during submission ([jobs.md](jobs.md#14-verification)).

Observability tracing added 96 tests, none needing a Langfuse server or the internet: they use the
production `LangfuseTracer` with an OpenTelemetry in-memory exporter (the exact payload that
would be sent), a recording fake trace, and a local HTTP server that plays a broken Langfuse.

- `test_observability_tracing.py` (13): one trace per workflow (id derived from the workflow
  id; two runs, two traces), final trace metadata, node observations with types and timings,
  failed nodes with error code/category, generations with model, prompt version, attempt and
  usage (no invented cost), failed generations, **planner repair** and **grounding
  regeneration/fallback** as `retry_kind`, the **MLflow link** for classification and
  regression, and **privacy** of everything exported for an analysis and an ML run
  (question, prompts, completions, data values, feature names, secret key absent).
- `test_observability_failures.py` (19): SDK exceptions in `start_observation`, `update`,
  `end`, `create_event` and `propagate_attributes`; a bug in our own metadata extraction; an
  exploding tracer, trace and LLM listener; a graph crash (trace closed as `failed`, error
  re-raised, listener detached); a server that answers 401, 500, garbage or hangs, and one
  that is unreachable: the workflow state is identical to an untraced run, the request path
  is never slowed, shutdown is bounded, and no key reaches the logs.
- `test_observability_unit.py` (44): the metadata allowlist and value rules, the SDK mask,
  the error-category table, retry kinds, the factory (disabled, incomplete, complete, client
  error), the no-op tracer, a trace going inert after its first failure, quiet loggers, the
  `service.name` resource.
- `test_observability_architecture.py` (8): the SDK and OpenTelemetry confined to
  `app/observability` (the SDK to one module), business logic never importing observability,
  every public trace method guarded, nodes tracing only through guarded helpers, the adapter
  never setting input/output and always installing the mask, span filter and private
  provider, trace inputs with identifier fields only.
- `test_observability_api.py` (3, real Postgres + S3 emulator): analysis and ML workflows over
  HTTP traced and linked (`mlflow_run_id` = the response's run id), a broken tracer still
  answering 200, the app starting without Langfuse and shutting the tracer down.
- The other 9 are existing parametrised architecture tests that now also cover the new
  modules.

Live check (not part of the suite): with the local `observability` profile, the smoke
scripts' workflows appear as complete traces and the ML trace's `mlflow_run_id` resolves to
the MLflow run (see [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)).

The ML engine (suite then 1128 tests, 99.0%) added 319, all on deterministic synthetic data or the sample CSVs,
none needing MLflow infrastructure:

- `test_ml_plan.py` (53): MLPlan structure (versioned defaults, policy order, class-name /
  import / code injection, extra fields, pathological splits, strict types, metric/task
  mismatch) and schema-aware validation (unknown and traversal-looking columns, types,
  identifiers, cardinality, missingness, classes, limits).
- `test_ml_preparation.py` (24): normalisation shared with inference, the invalid-target rule,
  every hard failure (too few rows, single/too many/tiny classes, constant target, target
  copy, high cardinality, mostly missing, matrix size) and warning.
- `test_ml_training.py` (26): registry = allowlist, fixed hyperparameters, candidate training
  and validation-based selection, beating the baseline, stratified 70/15/15 split,
  **determinism** (same seed = same metrics), **no leakage** (fitted imputer/scaler statistics
  equal the training split's), unknown categories and missing values at prediction time,
  regression, warnings (duplicates across splits, unseen categories, overfitting,
  near-perfect, convergence), undefined metrics as `null`.
- `test_ml_artifacts_tracking.py` (21): skops artifact without pickle or data rows, hash
  verification, tampered/missing/untrusted-type/non-pipeline artifacts refused, size limit;
  the **real MLflow client** on a temporary SQLite store (run, params incl. truncation,
  metrics, tags, nested candidate runs, artifacts, download and verified reload); mocked
  MLflow failures (safe errors, run marked failed); process isolation (same result as inline,
  **timeout kill**, **memory limit**, crash, error reporting without tracebacks).
- `test_agent_ml.py` (28): the ML route through the graph (planner request versioned and
  identifier-free, repair of invalid and unusable plans, class-name injection never reaching
  training, exhaustion, `cannot_plan`, provider failure, ML unavailable, every execution
  failure class, the trainer's own guard, ML narrative grounding and fallback, hostile column
  names, routing tables, topology, chart specs, demo model).
- `test_ml_architecture.py` (127): ML libraries confined to `app/services/ml`, the agent layer
  never trains directly, no pickle-family loaders or dynamic code anywhere, one verified model
  loader, no MLflow fluent API, closed LLM-producible structures, closed registry, owner-scoped
  repository reads, no network/storage in the training modules.
- `test_ml_models.py` (34, API, real Postgres + S3 emulator): training and evaluation over
  HTTP, what MLflow receives (no secrets or rows), version pinning, invalid plans and bodies,
  unusable data, row limit, MLflow not configured / failing (no model stored), model reads,
  immutable rows, structured deterministic predictions, prediction schema errors, tampered and
  unavailable artifacts, the model cache, **cross-user denial** for train/read/predict/list,
  the ML route of the workflow end to end.

LLM integration (suite then 809 tests, 98.6%) added 231:

- `test_llm_providers.py` (46): Anthropic and OpenAI-compatible providers through the real SDKs
  over a mock transport: request shape (system prompt caching, `output_config`/`response_format`,
  no tools, no sampling parameters for Anthropic), configurable base URL, usage metadata, stop
  reasons, timeout, connection failure, 401/403/429/5xx/529/4xx mapping, **no key or upstream
  text in errors or logs**, bounded SDK retries (transient retried, auth not), malformed answers;
  an answer the service rejected as invalid JSON (Groq `json_validate_failed`) is a repairable
  `LLM_MALFORMED_OUTPUT` and the rejected text is never read; a rejected request keeps only its
  HTTP status and an identifier-like error code; the planner's real request carries its JSON
  schema exactly once (counted in the HTTP body) with `json_schema`, with `json_object` (where
  the provider appends it to the system message) and with Anthropic.
- `test_llm_core.py` (70): configuration (fake needs no key; missing model/key/base URL,
  temperature with Anthropic, bounds; key never echoed), factory selection, fake provider,
  structured output (valid plan, missing field, invalid enum, wrong type, unknown field,
  SQL smuggled into a plan, inconsistent envelope, too-deep expression, malformed/fenced/empty
  JSON, truncation, oversize, refusal; `null` for an empty list and a left-out `reason`
  accepted, every other `null` or left-out field still rejected, API plans not normalized;
  field limits enforced although the prompt no longer states them), call records and safe
  logging, schema derivation
  (closed, non-recursive, refs resolve, depth unrolled; mutual recursion refused), data blocks,
  app startup with and without an LLM.
- `test_grounding.py` (39): supported statements pass (rounding, currency, percentages of
  ratios, dates and their parts); invented metrics, wrong numbers, computed shares/differences,
  unknown categories, unknown dates and causal/predictive/correlational/prescriptive claims are
  flagged; the fact-only narrative always passes.
- `test_agent_llm.py` (48): the graph through the provider abstraction with the fake provider:
  successful planning and grounded report, a plan with `null` for empty lists used at the first
  attempt, prompt rules and versions (every word the report prompt bans is one the grounding
  check rejects; the retry messages use none; the planner prompts do not repeat the answer
  schema), unsupported request (`cannot_plan`), repair of
  invalid plans and unusable answers, exhausted attempts, provider errors on routing and
  planning, refusals, routing that fails closed, narrative regeneration and fact-only fallback,
  **prompt injection** through column names, values, dataset name and question, a scripted
  "compromised" model, and injected filter values that stay bound data; the offline demo model.
- `test_llm_architecture.py` (48): SDKs confined to their provider modules; only the factory
  picks a provider and only config/factory read `LLM_PROVIDER`; graph code imports protocols
  only; LLM-facing modules import no data, storage, process or filesystem module; no model
  output has an SQL/code/identity/secret field; no tool-calling surface; a model-produced value
  reaches SQL only as a bound parameter.
- Existing agent/API tests updated for the new node (`report_narrative`), the default
  `PLANNING_ATTEMPTS_EXHAUSTED` code and the LLM metadata; new API tests for a provider timeout
  (504) and the deterministic (no-LLM) mode; every successful API workflow asserts a narrative
  that passed grounding on the real sample data. Architecture tests over agent modules grew with
  the new modules.

The real-provider smoke test (`scripts/smoke_llm_workflow.py`) is **opt-in** and outside the
suite (pytest collects only `backend/tests/`).

The agent workflow added 118: 30 graph tests with fake tools (happy path; planner, validation,
not-found, execution and unexpected failures; the bounded repair loop; routing tables; the
compiled topology; the executor's own guard; checkpointer compatibility), 39 component tests
(state bounds and no-secret fields, deterministic planner, VisualizationSpec rules and code-free
schema, ReportData key metrics), 28 architecture tests (static import, SQL-text and dynamic-code
bans across the agent layer; planner returns `AnalysisPlan`; the executor tool delegates to
`AnalysisEngine` with the bound owner), and 21 end-to-end tests over sales/customers/churn with
values recomputed from the CSVs.

The analytical engine added 170: 98 compiler tests (exact SQL and parameters, every rejection
path, malicious identifiers and values), 45 executor tests against real DuckDB (null
semantics, date buckets, limits, JSON safety, and **sandbox attacks**: `COPY`, `ATTACH`,
`INSTALL`, `LOAD`, file readers, multi-statements, timeouts, memory), 4 **Hypothesis property
tests** (300 generated cases: hostile column names through the real upload normaliser,
hostile values, random plans; each is executed and compared with a pure-Python answer), and
23 end-to-end tests over the real sample datasets, with expected values computed independently
from the CSVs with the `csv` module.

## 5. LLM / agent evaluation framework

Unit tests check the *code*. The evaluation checks the *system's answers*: a question goes
through the real workflow (router, planner, validator with the answer rules, compiler, sandboxed
DuckDB, visualization, report, grounded narrative), and the outcome is scored against expectations
stated independently of the implementation ([ADR-031](decisions.md#adr-031-evaluation-deterministic-three-layers-a-free-scripted-baseline)).

```bash
make eval                                          # or .\scripts\dev.ps1 eval; part of `check`
docker compose run --rm api python -m evals --json /tmp/eval.json   # also a JSON report
docker compose run --rm api python -m evals --only avg-performance  # selected cases (or --category)
# The configured provider (costs credits; the key is in the worker only): paced and resumable,
# see "Real-model runs" below.
docker compose run --rm --no-deps worker python -m evals --mode configured --run-dir eval-runs/<name>
```

**Dataset.** `sample_data/student_performance.csv` (1,000 rows; generated by
`scripts/generate_student_performance.py`, seeded): the columns of the public Student
Performance dataset, generated from a known linear relationship plus noise, with 16 missing
`Extracurricular Activities` values (a small group with the highest average, the trap for
"which group is highest?") and 20 missing `Sleep Hours`.

**Cases** (`backend/evals/cases.json`, schema in `evals/cases.py`): 43 cases in 19 categories,
on `student_performance.csv` unless a case names another sample file (`sales.csv` for growth
between dated periods).

| Category | Cases | What is checked |
|---|---|---|
| aggregation | 3 | average, row count, maximum |
| filtering | 3 | numeric and categorical filters |
| grouping | 2 | grouped average and median |
| top_bottom | 3 | top-1, top-3, bottom-1 (with missing keys excluded) |
| relationship | 1 | the answer shows the positive trend; the summary claims no correlation or cause |
| comparison | 2 | selected groups compared |
| missing_values | 3 | a breakdown keeps the missing group; top-N excludes it with a note, also when the model wrote the filter; counting missing values |
| unsupported | 3 | a correlation p-value (no such operation), forecasting, prompt injection: stable `UNSUPPORTED_REQUEST`, no number invented |
| share | 2 | a percentage of students (ratio of counts); each group's share of the total |
| difference | 1 | difference between two conditional averages |
| growth | 3 | percent change between two groups; 2024 → 2025 revenue on `sales.csv`; a baseline with no rows (no number, and a note) |
| correlation | 2 | Pearson r with its strength label; complete pairs only (pair count checked) |
| routing | 1 | a prediction question reaches the ML route (the evaluation has no ML engine: `ML_UNAVAILABLE`) |
| invalid_plan | 2 | repaired with the validator's feedback; never fixed: `PLANNING_ATTEMPTS_EXHAUSTED` |
| schema_mismatch | 2 | a plan with an SQL field, a summary with too many points: `LLM_SCHEMA_MISMATCH`, repaired |
| malformed_json | 2 | plan (exhausted) and summary (fact-only fallback naming the cause) |
| output_too_long | 1 | a cut-off plan: `LLM_OUTPUT_TOO_LONG`, repaired |
| ungrounded_summary | 4 | invented number and cause rejected (fact-only); regenerated and grounded; a correlation read as a cause; a percentage the model computed itself |
| provider_failure | 3 | refusal, timeout, a rate-limited summary (the answer still stands) |

**Scoring, in three layers** (each `pass`, `fail` or `n/a`; a case passes when no layer fails):

| Layer | Deterministic check |
|---|---|
| analytics | the engine's rows equal the **ground truth** computed from the CSV in plain Python (`evals/truth.py`, no shared code with the engine) with the documented semantics (missing values ignored by aggregates, missing group excluded from top-N); ordered where the question implies an order; `increasing_trend` (least-squares slope) or strict monotonicity for relationship questions |
| plan | status and stable failure code, intent, planning attempts, required aggregations, group keys, filters (column + operator; in a plan without groups, a filter inside a `count` aggregation counts too: a conditional count is the same answer), limit, relevant columns; warnings; per LLM task, the error code of each call (scripted runs) |
| narrative | source (`llm` / `fact_only`) and grounding status; every number in the text traceable to the ground truth or its context (counts, keys, plan values, warnings) within its written precision; required mentions; forbidden phrases (e.g. "correlat", "because"); the rejected issue codes and kinds |

No layer asks a model for a judgement.

**Report.** A table (case, category, analytics, plan, narrative, result) with a reason line for
every failed check, totals per category, and `TOTAL n: passed, failed, skipped`; `--json` writes
the same as JSON (`total`, `passed`, `failed`, `skipped`, per-case `layers`, `reasons`). The exit
status is 1 if any case that ran failed.

**Modes.** `scripted` (default) answers with each case's `script` through the fake provider and
the offline demo responder: free, deterministic, and able to inject failures. `configured` uses
the provider from `LLM_PROVIDER`, ignores scripts and skips the 14 `scripted_only` cases; it
measures a real model's routing, planning and summaries against the same expectations. From
the command line it needs `--run-dir`: it is always paced, budgeted and resumable.

### Real-model runs: paced, budgeted, resumable

A free API tier allows few tokens per minute and per day (Groq's free tier for
`openai/gpt-oss-120b`: about 30 requests and 8,000 tokens per minute and 200,000 tokens per
day; check the provider's limits page). An analysis case normally makes 3 calls (route, plan,
report) and at most 5 (a repaired plan, a regenerated summary); the planner's prompt alone is
about 5,000 tokens. The 29 cases a real model runs normally make 81 calls (at most 143), roughly
240,000 tokens: two days on that tier.

```bash
# 1. What would run: expected calls and tokens, today's budget. No model call, nothing written.
docker compose run --rm --no-deps worker python -m evals --mode configured --run-dir eval-runs/groq --dry-run
# 2. Run; it stops by itself at the daily budget. The same command resumes (e.g. the next day).
docker compose run --rm --no-deps worker python -m evals --mode configured --run-dir eval-runs/groq
# 3. Compare with the offline baseline, by category (no model call).
docker compose run --rm --no-deps worker python -m evals.compare eval-runs/groq
```

| Option | Default | Meaning |
|---|---|---|
| `--run-dir` | required | the run's directory, relative to `backend/` in the container; `eval-runs/` is ignored by git and by the image build |
| `--only a,b` / `--category c` | all cases | select cases (`--category` can repeat) |
| `--max-cases N` | no limit | finish at most N cases in this invocation |
| `--rpm` | 20 | requests per minute (a minimum gap of 3 s between requests) |
| `--tpm-budget` | 7,000 | tokens in any 60 s: a call waits until the last minute's tokens plus its estimate fit |
| `--daily-token-budget` | 150,000 | tokens per UTC day: a call that would pass it is refused before it is sent |
| `--case-reserve` | 20,000 | a case starts only if this much is left today (one case's worst case), so no case is cut short by the budget |
| `--dry-run` | | show what would run; no model call, nothing written |

**How the quota is protected.** Every call goes through `PacedProvider` (`evals/pacing.py`): it
waits for the request gap and for room in the per-minute token window, and refuses a call
(`LLM_USAGE_LIMIT_EXCEEDED`, before any request is made) that would pass the day's budget. A
call's estimate is the largest call of the same task seen so far (until then: route 1,000, plan
7,000, ML plan 3,500, report 2,500). The tokens the provider reports are recorded after every
call in `eval-runs/usage.json`, shared by every run in that directory (one quota), so the day's
total and the last minute's calls survive a restart. A rate-limited or rejected request counts
as a request with no tokens; a timed-out one counts its estimate. The fake provider is not
paced and has no budget.

**Interruptions are not scored.** A case whose call fails for a reason outside the model's
answer (rate limit, timeout, provider unavailable, credentials, a rejected request, the budget)
says nothing about the model, so it is neither scored nor stored. After a rate limit, timeout
or unavailability the case runs once more after a 65 s pause; otherwise, or if that fails too,
the run stops. A refusal is the model's answer and is scored, and so is an answer the service
rejected as invalid JSON (Groq's `json_validate_failed`, mapped to `LLM_MALFORMED_OUTPUT` and
repaired by the workflow). The progress output names every failed call's code, with the
provider's HTTP status and short error code when it gave them.

**Too large for the provider's tier.** A request the provider refuses as larger than it accepts
(HTTP 413; on Groq's free tier, larger than the whole 8,000-token per-minute limit) cannot pass
by waiting. The case is stored as **not scored** (`outcome: too_large`, no layers), shown as
`SKIP` with the reason, listed apart in the comparison, and skipped when the run resumes; the
run goes on with the next case. Its calls still count in the usage figures.

**Resume.** Each finished case is appended to `<run-dir>/results.jsonl` and flushed to disk
before the next one starts; the same command skips finished cases. A line cut off by a crash is
ignored and its case runs again. `manifest.json` records the provider, model, prompt versions,
the hashes of the case file and of the sample data, and the settings that change answers; a run
directory made differently is refused (exit status 4) rather than mixed. A record holds the
scores, each call's task, status, tokens and latency, and the final summary with any rejected
fragments; never a prompt. For diagnosis it also holds the plan that ran (once validated) and
its SQL, whose values are bound parameters and not stored, and every rejected planning attempt
as `{attempt, stage, path, code}` (`evals/diagnostics.py`): `stage` says whether the model's
answer had the wrong structure (`answer`) or a well-formed plan broke the dataset's rules
(`validation`); the path keeps only schema field names and list positions (a key the model
invented becomes `*`), and no message or text of a rejected answer is stored. The score's
reasons describe a plan only once it passed validation ("no validated plan" otherwise), in
offline runs too. A call's recorded latency leaves out the time it waited for the pacer (each
call's real wait is measured; records written before this keep their latencies). Exit status
of a configured run: 0 every selected case finished and
passed, 1 a case failed, 3 stopped early or cases left (run the same command again), 4 the run
directory cannot be used.

**Comparison** (`python -m evals.compare <run-dir>`): runs the scripted baseline on the
finished cases (free) and writes `comparison.md` and `comparison.json` into the run directory:
pass counts offline and with the real model, overall and per category, with the real model's
per-layer results; the cases that pass offline but fail with the real model, with the reasons;
calls, tokens and latency per task, plan repairs, and how the summaries were produced (first
attempt, regenerated, fact-only and why). The offline-only cases are listed separately.

**Tests of the evaluator** (`tests/unit/test_evaluation.py`): the baseline passes and covers
every category; with the missing-group rule disabled the evaluation fails the top-group case in
the analytics and plan layers (the regression found in live testing); a wrong expected order
fails only the analytics layer; a misread filter fails the plan layer; an untraceable number,
a missing mention or a forbidden claim fails the narrative layer; ground-truth semantics
(missing values, `ne`, `in`, top-N exclusion); report text and JSON; duplicate case ids; the
command line. `tests/unit/test_evaluation_paced.py` covers real-model runs with the fake
provider and a fake clock: request spacing, the per-minute window, the daily budget (refused
before sending, a new UTC day, a case that does not fit), the ledger across restarts, failed
calls' cost, resuming, a cut-off or damaged record, a run directory from another model, the
summary kept but no prompt, a transient failure run once more, an interruption that stops the
run unscored, the expected calls per case against the real workflow, the dry run, the command
line and the comparison report.

### Real-model results (Groq, gpt-oss-120b, free tier)

The 29 cases a real model can run, against `openai/gpt-oss-120b` on Groq's free tier (8,000
tokens per minute, about 200,000 per day), paced and resumed over several days. Every run found
something a real user would also have met; each fix was tested offline, then measured again in a
fresh run (new prompt versions need a new run directory):

| Run | Prompts (plan / report) | Passed (of scored) | Refused as too large | Second plans | Tokens | Found, and fixed |
|---|---|---|---|---|---|---|
| First full run | planner-v3 / report-v3 | 18 / 26 (69%) | 3 | 8 | 320,435 | Groq refused answers that were not valid JSON, which failed the question → treated as a repairable malformed answer; correct plans failed over-strict checks (correlation column order, conditional counts) → evaluation fixes; plan diagnostics added to the records |
| Diagnostics (8 cases) | planner-v3 / report-v3 | – | – | 7 | 135,779 | a third of the first plans wrote `null` for empty lists and were rejected → `null` means "nothing" ([agents.md](agents.md#32-structured-output)); missing groups dropped in plain breakdowns and causal words in summaries → planner-v4, report-v4 |
| v4 run | planner-v4 / report-v4 | 22 / 24 (92%) | 5 | 0 | 223,164 | no plan rejected any more; the plan request (about 7,300 tokens) was at the free per-request limit because the answer schema was sent twice → sent once |
| **v5 run (final)** | planner-v5 / report-v4 | **27 / 29 (93%)** | **0** | **0** | **188,094** | – |

The final run, in detail: analytics 24/25, plan 29/29, narrative 24/25; 84 calls, none failed; a
plan request averages about 4,300 tokens (about 7,500 before), a question about 6,500; 25
summaries, 22 written at the first attempt, 2 after one regeneration, 1 fact-only. The sales
case, refused as too large in every earlier run, passed. Its two failures give no wrong number:

- `compare-extracurricular`: the model adds the missing group as a third row to a comparison of
  named groups, although the prompt asks it not to; the two named groups' averages are right.
- `growth-from-a-missing-baseline`: the plan and the note that the change cannot be computed are
  right, but the model explained the missing value with "because" in both attempts, so the
  grounding check rejected the text and the fact-only summary was shown.

These runs were recorded before the evaluation left the pacing wait out of a call's latency, so
their latency figures include the waits and are not the model's response times; runs recorded
since report the call alone.

### Known limitations of the evaluation

- 43 cases on two synthetic datasets: indicative of behaviour, not a statistical measure.
- The scripted baseline proves the pipeline around the model (validation, repair, grounding,
  fallbacks, answer rules), not a model's quality; that needs `--mode configured`.
- Plan expectations accept extra harmless operations but require the listed ones; a real model
  that answers correctly in an unexpected but valid way can fail the plan layer while passing the
  analytics layer: read the layers separately.
- ML training and evaluation quality are not part of it (routing to ML is); the ML engine has its
  own tests against known ground truth.
- The narrative check is lexical, like the grounding check: it verifies numbers, mentions and
  forbidden phrases, not whether a sentence attributes a number to the right group.
- One real-model run is one sample: a model's answers vary between runs.
- The token ledger sees only the evaluation's own calls. The web app with the same key draws on
  the same provider quota (do not use it during a run), and a provider's daily window need not
  be the UTC day: the budget leaves headroom for both.
- On Groq's free tier a request larger than the whole 8,000-token per-minute limit is refused
  (HTTP 413). With the schema sent once a planning request is about 4,300 tokens and none was
  refused in the final run; a much wider dataset or a long repair could still reach the limit.
  Such cases are not scored, and the application fails such a question with
  `LLM_REQUEST_FAILED` (logged as `llm_request_rejected: HTTP 413`).

## 6. Memory and capacity benchmark (production-like stack)

Can the whole application (API, worker, MLflow, PostgreSQL, Redis, web server) run on a server
with 2 vCPUs and 2 GiB of memory? `scripts/memory_benchmark.py` answers it with measurements on
`infrastructure/docker/compose.prodlike.yml`, a stack separate from the development one: runtime
images, no API documentation, the small-server settings (one job at a time, a 768 MiB limit per
training process, 256 MiB per query, two models in memory, numerical thread pools sized to two
CPUs, two malloc arenas, PostgreSQL with 32 MB of shared buffers) and every application
container on the same two CPUs. Features and data limits are the defaults: uploads up to 50 MiB,
1,000,000 rows, 50,000 training rows and 50 features.

```bash
python scripts/memory_benchmark.py up [--enforce]   # --enforce: limits that add up to 1.5 GiB
python scripts/memory_benchmark.py run --out .benchmark-out/<name> --browser
python scripts/memory_benchmark.py stop
```

A sampler container reads each container's cgroup counters once a second (process memory,
working set, swap, out-of-memory kills); nothing runs inside the measured containers. The
workloads go through the web server like a browser: 5 minutes idle, the three smoke scripts,
the browser smoke test, 8 trained models with cached predictions, then the largest inputs the
limits accept (a 48 MiB CSV of 905,994 rows, a 46.8 MiB spreadsheet of 9.4 million cells, a
50,000 × 50 training), four operations alone and the same four at once (an ML job, an analysis
job, an explicit training and an upload). The budget assumes about 0.5 GiB of a 2 GiB server for
the operating system, Docker and the agents: 1.5 GiB for the containers (1.2 GiB idle), at most
512 MiB of swap. The S3 emulator is reported apart: on a server it is S3.

| Criterion | Run A: no limits | Run B: limits = 1.5 GiB | Run C: as B, PostgreSQL sized for its buffers |
|---|---|---|---|
| P1 every workload passes | pass | **fail** (2 requests, HTTP 500) | pass |
| P2 no OOM kill, no restart | pass | **fail** (PostgreSQL restarted) | pass |
| P3 idle ≤ 1.2 GiB | pass (955 MiB) | pass (1,069 MiB) | pass (1,060 MiB) |
| P4 light ≤ 1.5 GiB, no swap | **fail** by the strict rule: memory 1,423 MiB passes, but 0.1 MiB was swapped (by the Docker VM, already while idle) | **fail** (210 MiB swap) | **fail** (253 MiB swap) |
| P5 heavy ≤ 1.5 GiB, ≤ 512 MiB swap, ≤ 2× alone | **fail** (1,716 MiB; up to 2.7× slower) | **fail** (432 MiB swap; failed requests) | **fail** (510 MiB swap; up to 2.9× slower) |
| P6 /health p95 < 500 ms | pass (45 ms) | pass (40 ms) | pass (44 ms) |
| P7 MLflow keeps runs and artifacts | pass | pass | pass |

What the runs show (2026-10-21, Docker Desktop, cgroup v1, x86):

- **Without limits**, the containers peak at 1,423 MiB of process memory in normal use and at
  1,716 MiB (1,863 MiB working set) with the largest inputs. The API holds the largest peaks
  (791 MiB) because an explicit training runs in its request; the worker peaks at 531 MiB,
  MLflow at 379 MiB.
- **With limits adding up to 1.5 GiB**, everything works when PostgreSQL has room for its shared
  buffers (Run C), but only with swap: about 250 MiB in normal use and 510 MiB with the largest
  inputs. At 56 MiB PostgreSQL was killed under concurrent load and every request using the
  database failed until it had recovered (Run B).
- **Concurrency on two CPUs** makes CPU-heavy operations 2.7–2.9× slower than alone; with one
  job at a time a short job can also wait behind a long one (10.8 s once). That is CPU, not
  memory.

Effect of the memory work, measured on the development stack before and after:

| Change | Before | After |
|---|---|---|
| MLflow job system off (idle MLflow) | 1,734 MiB, 10 processes | 360 MiB, 2 processes |
| Application containers, idle | 2,465 MiB | 1,086 MiB |
| Application containers after the ML smoke test | 2,952 MiB | 1,584 MiB |
| Largest allowed spreadsheet (9.4 million cells), peak of the reading process | 668 MiB | 362 MiB |

### After the hardening: Runs D and E (4 GiB thresholds)

The benchmark now also fails a run whose telemetry is incomplete (**P0**: every container
sampled once a second with no gap over 5 s, the Docker VM's memory, each container's processes
every 5 s, the health probe), records the tested configuration (Docker host, image IDs, CPU
pinning, limits, non-secret settings, hashes of the Compose file and of the tool), reports
`/health` latency per phase, checks only the MLflow runs it created (each finished, with
params, metrics and the model), adds adversarial spreadsheets (mixed types with date-styled
cells, formulas, error cells, 32,767-character texts and ragged rows; 501 columns; a part
compressed more than 250 to 1) and refuses an output folder that already holds results (Runs
A–C are unchanged). The criteria's budgets are arguments; Runs D and E use a 4 GiB server's:
3.5 GiB for the containers, 2 GiB idle, 256 MiB of swap.

| Criterion | Run D | Run E |
|---|---|---|
| P0 telemetry complete | pass | pass |
| P1 every workload passes | **fail**: the adversarial spreadsheets came from a broken generator (an invalid `styles.xml`; the application rightly answered `422 MALFORMED_DATASET`) | pass (mixed types stored exactly, 501 columns `DATASET_LIMIT_EXCEEDED`, the over-compressed part refused before parsing) |
| P2 no OOM kill, no restart | pass | pass |
| P3 idle ≤ 2 GiB | pass (1,062 MiB) | pass (1,556 MiB, idle after Run D's work, no restart in between) |
| P4 light ≤ 3.5 GiB, no swap | **fail** by the strict rule: 1,503 MiB, but 0.5 MiB swapped by the Docker VM | **fail** by the strict rule: 1,626 MiB, 1.5 MiB swapped by the VM |
| P5 heavy ≤ 3.5 GiB, ≤ 256 MiB swap, ≤ 2× alone | **fail** on time only: 1,803 MiB, 1.5 MiB swap; the ML job 3.25× | **fail** on time only: 1,809 MiB, 3.5 MiB swap; the ML job 2.7× |
| P6 /health p95 < 500 ms | pass (41 ms) | pass (42 ms; max 355 ms) |
| P7 this run's MLflow runs complete | pass (13 runs) | pass (13 runs) |

- **Memory fits a 4 GiB server with room to spare:** at most 1.8 GiB for the containers (2.0
  GiB working set) with the largest inputs, plus about 0.5 GiB for the operating system. The API
  holds the largest peak (846 MiB: an explicit training runs in its request).
- **P4** fails on the strict "no swap" rule only: the Docker VM swaps out a few MiB of idle pages
  on its own (the VM never had less than 1.9 GiB available).
- **P5** fails on time only, and by design: a training waits for the one training slot, so the
  ML job's training runs after the explicit one.

### Fail-closed admission and isolated steps: Run F

The benchmark now also reports, under concurrency, each operation's time split from the API
and worker logs (end to end, waiting in the broker's queue, waiting for an admission slot,
and active work), the Docker VM's swap activity (MiB swapped in and out, the highest swap-in
rate), PostgreSQL's open connections (sampled every 5 s), and a mixed-type spreadsheet at the
upload limit (every column mixes numbers, text, dates and booleans, so each is kept as exact
text). It opens admissions before the idle phase (a new or restarted Redis pauses them for one
lease; at the time of these runs that was keyed on the admission marker, now on each kind's
state).
P0–P7 are defined as before. Run F used the same stack, settings and arguments as Run E, on
the code with fail-closed admission and heavy steps in child processes.

| Criterion | Run F |
|---|---|
| P0 telemetry complete | pass |
| P1 every workload passes | **fail**: the 50,000 × 50 training answered `422 ML_MEMORY_LIMIT` after 5 s (a regression, below); the mixed-type spreadsheet answered `422 MALFORMED_DATASET` (the generator's fault, below) |
| P2 no OOM kill, no restart | pass |
| P3 idle ≤ 2 GiB | pass (1,384 MiB) |
| P4 light ≤ 3.5 GiB, no swap | **fail** by the strict rule: 1,514 MiB, 0.5 MiB swapped by the Docker VM |
| P5 heavy ≤ 3.5 GiB, ≤ 256 MiB swap, ≤ 2× alone | **fail** on time only: 1,746 MiB, 1 MiB swap; the ML job 2.61× (it waited 5.5 s for the training slot; its active time was 0.97× its time alone) |
| P6 /health p95 < 500 ms | pass (27 ms; max 118 ms) |
| P7 this run's MLflow runs complete | pass (12 runs) |

- **The training regression.** The training child's memory limit (`RLIMIT_DATA`, the
  small-server setting of 768 MiB) counts the address space the child inherits from the fork
  server. With the upload and query modules preloaded there, a fresh child started at 478 MB
  instead of 297 MB: DuckDB alone reserves about 170 MB (its resident memory grows by about
  6 MB). Fixed by not preloading DuckDB (a query's child imports it in about 75 ms; a fresh
  child now starts at about 309 MB), with a test that the preloaded modules do not load it.
  The limit itself is unchanged.
- **The spreadsheet.** The generator wrote a sheet larger than the 512 MiB uncompressed limit,
  which the application refuses by design; it now stops at 480 MiB.
- **Memory** peaked at 1,746 MiB for the containers (Run E: 1,809), the API at 768 MiB (Run E:
  846): parsed tables and training data no longer live in the API process.
- **PostgreSQL connections** peaked at 13 (9 to the application database, 4 to MLflow's,
  the probe included), within the 21 the pools allow.
- **Under concurrency** (seconds): the ML job 9.2 end to end, 5.5 of them waiting for the
  training slot, 3.2 active (3.4 alone); the analysis job 9.8 end to end, 9.4 of them in the
  broker's queue (one job at a time) and 0.1 active; the explicit training 5.0 (3.5 alone);
  the upload 3.7 (3.0 alone).

### Run G: both fixes verified

Run G repeated Run F on the code with DuckDB not preloaded and the generator within the
limits (same arguments).

| Criterion | Run G |
|---|---|
| P0 telemetry complete | pass |
| P1 every workload passes | **fail**: one check of the browser smoke test ("anonymous visitor lands on the login page") |
| P2 no OOM kill, no restart | pass |
| P3 idle ≤ 2 GiB | pass (1,371 MiB) |
| P4 light ≤ 3.5 GiB, no swap | **fail** by the strict rule: 1,538 MiB, 34 MiB swapped (the Docker VM had about 900 MiB in swap from the start of this run) |
| P5 heavy ≤ 3.5 GiB, ≤ 256 MiB swap, ≤ 2× alone | **fail** on time only: 2,128 MiB, 46 MiB swap; the ML job 2.09× (3.5 s waiting for the training slot; active 1.02× alone) |
| P6 /health p95 < 500 ms | pass (23 ms; max 372 ms) |
| P7 this run's MLflow runs complete | pass (13 runs) |

- **Fixed:** the 50,000 × 50 training passed in 23 s under the unchanged 768 MiB limit; the
  mixed-type spreadsheet (904,164 rows × 12 columns, 39.2 MiB, every column stored as exact
  text) was accepted in 201 s.
- **The browser check** looked for the login page with a check that does not wait
  (`isVisible()`), right after opening the page, while the Docker VM was swapping (up to
  1,539 pages a second in that phase); the next step, which waits, found the page and every
  other check passed. The frontend image was the one that passed in Run F. The check now waits
  for the page (up to 15 s), and the browser smoke test then passed four times in a row on the
  same stack.
- **Memory:** the new mixed-type spreadsheet is the costliest input: its upload's child
  process peaked at 749 MiB, the API container at 1,206 MiB, all containers at 2,128 MiB:
  within the 4 GiB thresholds, and outside the API process once the upload ends.
- **PostgreSQL connections** peaked at 12 (8 to the application database, 4 to MLflow's).
- **Under concurrency** (seconds): the ML job 9.7 end to end (2.4 in the broker's queue, 3.5
  waiting for the training slot, 3.3 active, 3.3 alone); the analysis job 0.7 (0.4 active, 0.3
  alone); the training 5.0 (3.2 alone); the upload 4.6 (2.5 alone).

### Run H: the final code

After Run G, the failure drills (section 7 of [security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends))
found that a call to an unreachable Redis could block beyond its socket timeouts and delay a
revocation; every store call now has its caller's deadline. Run H measured that final code,
with the waiting browser check, on the same stack and arguments.

| Criterion | Run H |
|---|---|
| P0 telemetry complete | pass |
| P1 every workload passes | pass (the browser smoke test, both large spreadsheets, the 50,000 × 50 training included) |
| P2 no OOM kill, no restart | pass |
| P3 idle ≤ 2 GiB | pass (1,382 MiB) |
| P4 light ≤ 3.5 GiB, no swap | **fail** by the strict rule: 1,512 MiB, 68.5 MiB swapped (the Docker VM held about 1.06 GiB in swap from the start) |
| P5 heavy ≤ 3.5 GiB, ≤ 256 MiB swap, ≤ 2× alone | pass: 2,114 MiB, 79 MiB swap, every operation ≤ 1.85× (but see below) |
| P6 /health p95 < 500 ms | pass (22 ms; max 48 ms) |
| P7 this run's MLflow runs complete | pass (13 runs) |

- **P5 passes, but not because anything got faster:** the ML job's time alone was 6.5 s this
  time (3.3–3.4 s in Runs F and G), so its ratio fell to 1.23; under concurrency it still
  waited 4.5 s for the training slot. The explicit training was 1.85× its time alone and the
  upload 1.64×. A single run on a busy laptop VM does not settle the time criterion either
  way.
- **Memory:** 2,114 MiB for the containers at the heaviest (the mixed-type spreadsheet's
  upload child peaked at 766 MiB), 79 MiB of container swap; the Docker VM swapped in up to
  1,975 pages a second during the heavy phase, which is this machine's VM (8 GiB, the
  development stack running beside it), not a server.
- **PostgreSQL connections** peaked at 12; `/health` p95 22 ms.
- Runs A–G are unchanged, with their results as recorded.

### Integrity checks added afterwards

P0 now also checks that a measurement is sound: the same containers at the end of the run as
at the start, no sample reading no memory, API and worker memory that moves, the PostgreSQL
probe answering, admission telemetry for every timed operation, and no negative active time.
`memory_benchmark.py recheck` applies these checks to a finished run's files and writes
nothing. Applied to Runs A–H, it found no problem in what they recorded; what earlier runs did
not record (the containers at the end, how often the probe answered; for Runs A–E the
per-operation timing) cannot be checked, and is listed as such. Every run keeps its files
(their checksums were the same before and after) and its recorded verdict.

### 4 GiB production acceptance (defined before the run; not run yet)

The local runs measure the containers inside the Docker Desktop VM (8 GiB) and cannot prove
that a 4 GiB server is enough: the operating system's own share, swap on EBS, the production
configuration (`production.conf` with 256 MB of shared buffers, the production database roles)
and the real CPUs are all different. The 4 GiB size is accepted only by a run on a real
server, against these criteria, fixed now so that the result cannot move them. They are
separate from P0–P7: the earlier runs and their results stay as they are, and no earlier
failure is reclassified.

**Server and configuration.** One on-demand x86 EC2 instance with 4 GiB and 2 vCPUs, not
burstable (no CPU credits), Amazon Linux 2023 with Docker, swap as production will have it (a
1 GiB swap file), the production Compose configuration (`APP_ENV=production`, the database
roles and `production.conf`, admission and process isolation as production requires) and the
same benchmark workloads and inputs as Run H, through the web server. Started and destroyed
for the run only (a few hours of one small instance), with the owner's approval.

| Criterion | Pass when |
|---|---|
| A0 telemetry | complete, as P0, plus the host's own `/proc/meminfo` and `/proc/vmstat` (not a VM's) |
| A1 workloads | every workload passes, the largest inputs, the mixed-type spreadsheet and the concurrency test included; no request answers 5xx except a `SERVER_BUSY` the test itself provokes |
| A2 no kill | no out-of-memory kill (cgroup counters and the kernel log), no container restart |
| A3 host memory | the host's available memory never below 400 MiB (10 %) |
| A4 swap | at most 512 MiB in use, and no 10-second window swapping in more than 4 MiB/s (idle pages may go to swap; a working set may not live there) |
| A5 response | `/health` p95 under 500 ms; under concurrency each operation's active time (execution minus admission wait) at most 2× its active time alone; admission and queue waits are reported, not judged |
| A6 database | at most 21 client connections (plus the probe); PostgreSQL's process memory reported against the [database.md](database.md) estimate |
| A7 tracking | every MLflow run of the run complete, as P7 |
| A8 admission | no `admission_revoked`, `admission_stop_overdue` or `isolated_step_not_stopped` in the logs (no fault is injected during the measured run) |
| A9 drills | afterwards, on the same server: the failure tests described above (Redis stopped, restarted, its admission state lost, the API killed during a training) behave as they do locally |

The result is recorded like the local runs: the report, the tested configuration and the
instance type, next to these criteria, whatever the outcome.

### The A0-A9 harness

`scripts/acceptance.py` turns the criteria above into one verdict from the run's own files, on
the instance (procedure: [runbook.md](runbook.md#acceptance-run-a0-a9)). Its thresholds are
constants in the script, copied from the table; the run cannot pass by changing a setting, and
missing evidence fails its criterion instead of being assumed.

| Step | What it does | Evidence |
|---|---|---|
| `run` | the benchmark (the Run H workloads and inputs, through the frontend) plus the **combined maximum**, which Run H never measured: every admission slot held at once (below) | `report.json`, `samples.jsonl` (host `/proc/meminfo` and `/proc/vmstat` every second), `acceptance-run.json` (the run's id, the release: tag, digests and the images running at the start and the end; the SHA-256 of the two files; the kernel log, Docker events, 5xx answers with request ids, admission log events, answer sizes, and whether the logs were read completely) |
| `browser` | the Playwright smoke against the running release, from a container on its edge network | `acceptance-browser.json` |
| `drills` | Redis stopped, restarted and its admission state lost, the API killed during a training, each with the times of grants, revocations, stops, kills and the next grant; a backup and a restore on the server | `acceptance-drills.json` |
| `record` | the operator's drills: a reboot, a rollback (and a deploy back) and a restore from S3 | `acceptance-manual.json` |
| `evaluate` | A0-A9 from those files | `acceptance.json`, `acceptance.md` (each failure with its reason) |

It is stricter than the table, decided now as well, and it derives every verdict from recorded
values rather than a stored "passed":

- **Bound evidence** (A0): one run id (32 hex digits) and one whole release identity in every
  file: the tag (`sha-<40 hex>`), the three images each in its own repository under that tag and
  pinned by digest, the host bundle's digest, and the images api, worker, frontend and MLflow
  ran, at the start and the end; and the measured files' checksums. Evidence of another run or
  release, any part of the identity missing or malformed, or files changed after the run, fail.
- **The runtime configuration** (A0): the capacity settings (the three slot counts,
  `ML_MAX_MODEL_LOADS`, `ADMISSION_LEASE_SECONDS`) as the release's settings file sets them and
  as the running api and worker run them: each container's own effective settings (the
  application's `get_settings()`, run in it), its id, image reference, image id and that image's
  registry digest. Every setting must be set, within the application's bounds, the same in the
  file and both containers, which run the release's backend image by its digest, and the same
  at both ends of the run; `run` and `drills` refuse to start otherwise. The combined maximum
  and the drills are judged against this capacity, never against a default.
- **Complete evidence** (A0, A8): the host samples are one series: every line strict JSON (no
  NaN or Infinity), every timestamp finite and later than the one before it (none repeated,
  none going back) and inside the run, every counter a non-negative whole number, the
  available memory within the total, the swap counters never going backwards. A counter that
  could not be read or parsed (`/proc/meminfo`, `/proc/vmstat`) is missing, never zero; one
  invalid sample invalidates the series, none is skipped. The series covers the measured run
  (the first workload's start to the last one's end, both ends included): no stretch longer than
  5 s without a sample and at least 0.9 a second; the swap-in rate comes from real pairs of
  samples 5 to 10 s apart, and none means not measured (A0 and A4 fail), never "no swapping".
  The logs were read (no error, no malformed record) and show the run's admissions: a count of
  zero forbidden events in logs that saw nothing proves nothing.
- **Every workload** (A1): an explicit list of the 17 phases the benchmark runs (idle, the light
  smokes, the largest inputs, the timed phases, the combined maximum, the checks). Every entry is
  checked before anything is read from it: a phase object, each exactly once and in that order,
  in its group, passed (true, not a lookalike), with finite times inside the run, after the one
  before; a null, a string or a malformed entry is reported, never skipped.
- **The counters** (A2): out-of-memory kills and restarts as a non-negative count, and Docker's
  OOMKilled as true or false, for each of the six measured services, in that exact shape; a null,
  a missing service, an unread counter or another type is unknown, never zero.
- **5xx** (A1): only a 503 whose request id the benchmark recorded as an intended `SERVER_BUSY`
  is accepted (no workload provokes one today, so none is).
- **The combined maximum** (A1): the upload is admitted first; then the 50,000 x 50 training, an
  ML job, one loop of the largest query per query slot (for as long as the upload runs) and one
  cold-model prediction per load the release allows (at least four) start. From the logs: each
  step's slot interval (`admission_granted` to `admission_released`) and each model load's
  (`ml_model_loaded`). Only a stretch of at least 5 s in which every slot (upload 1, query 2,
  training 1: the runtime configuration's) was held at once, with exactly as many model loads
  overlapping in it as `ML_MAX_MODEL_LOADS` allows (never capped at two; more than the limit
  fails too), counts; its window must lie within the phase, its seconds match it, and the host
  samples cover it (no 5 s gap, at least 0.8 a second). Concurrent requests whose slots never
  overlapped do not count, and the phase then fails as an incomplete capacity test.
- **Every ratio** (A5): all four operations' active-time ratios must be there.
- **Drills from their own times** (A9): the training holds its slot when Redis stops, restarts or
  loses its state, or when the API is killed; the step stops before its lease runs out; the
  waiting job is granted only after the training released its slot, or after the step stopped
  and the pause that Redis itself recorded (the time admissions reopen, read from Redis after a
  restart or a lost state). After the API's kill the dead holder's lease is read from Redis
  0.5 s later (exactly one holder, its expiry after the kill and within a lease of it), and the
  waiting job must be granted between 0.5 s before that expiry and 5 s after it; the killed
  API's container, and its child with it, is gone within 10 s. The drills are timed against the
  lease the release runs with, on the runtime configuration the run measured. Every required
  drill must be there.
- A0 also requires a readable kernel log (A2 relies on it); A9 includes the reboot, the rollback
  and the restore from S3; A6 counts the probe's own connection with the pools' 21 (at most 22).

`infrastructure/aws/tests/test_acceptance.py` starts from a complete, consistent evidence set
(every workload, a sample a second across the run, every drill with its lease evidence) that
passes, then omits or corrupts one thing at a time (80 cases: an unprovoked 503, a drill left
out, an empty admission count, a missing ratio, swap counters missing, a log that could not be
read, a malformed record, an image of another release, a changed file, a drill whose times are
out of order) and asserts that the run fails, on the right criterion, for the stated reason.
The second review's 21 counterexamples, each of which passed before, are reproduced one by one
(only the timed and combined phases recorded; unreadable `/proc/vmstat` read as zero; the job
granted before the dead holder's lease ran out; a missing or foreign host-bundle digest, runtime
image or tag), and the sampler's own parsing is run on unreadable and malformed `/proc` files.
The third review's 61 counterexamples (`THIRD_REVIEW_COUNTEREXAMPLES`; 16 of them reproduced
first as false passes of the evaluator as it was) fail the same way: 90 identical samples at one
timestamp in a 100 s run, duplicated, reversed, NaN, infinite, text or boolean timestamps, no
sample at either end of the run or across the every-slot window, a swap counter going
backwards; null, numeric, empty, partial, mistyped or negative OOM and restart counters; null,
string, numeric and malformed phase entries beside the 17, two workloads at one moment; a
release allowing four model loads tested with two, an api or worker whose settings differ from
the file, a setting missing, out of bounds or mistyped, another image, the configuration
changing during the run, the drills on another lease or configuration.
`test_combined_maximum.py` checks the overlap measurement: concurrent requests that never held
their slots together are not an overlap.

`test_acceptance_contract.py` runs the collector itself into the evaluator: `run`, `drills`,
`browser`, `record` and `evaluate`, end to end, against a stand-in production stack that only
fakes the boundaries (a `docker` that answers from it; an admission store with leases, pauses,
restarts and lost state; the API and worker holding, renewing and losing slots in real time and
the API killed; the logs they write; the benchmark's own sampler on a fake /proc and cgroup
tree; each container's settings from the real `get_settings()`). Workloads that only make load
answer at once; the combined maximum's measurement and every drill run as on the instance. The
complete collection passes A0-A9 (a real 11 s every-slot overlap with both model loads in it),
holds the 17-phase manifest, the runtime settings and release identity, one ordered series
covering the run and the overlap, and the exact schema; operator steps not recorded, the dead
holder's lease unreadable, or the sampler dying mid-run each fail their criterion alone, and a
worker on other settings or an unsupported model-load limit is refused before anything runs.

### The local production smoke (before any instance)

`infrastructure/aws/smoke/run_smoke.py` runs the exact release on the laptop: the four images
built as CI builds them, the host bundle unpacked as the instance unpacks it,
`compose.production.yml` with `APP_ENV=production`, the production database roles and Redis with
a password, and an S3 emulator in place of AWS (project `ada-smoke`, its own networks, no
Docker volume; the development stack and other projects untouched). It proves that the release
works and is hardened as designed, not that 4 GiB is enough: the Docker Desktop VM is not the
server.

| Run | Settings | Result |
|---|---|---|
| smoke 5 | child limits off; calibration on | 44/44 checks: health and hardening, the API smokes and the browser smoke, the largest uploads, query and training, the calibration, backup, drill, upload to S3, a second upload replaced nothing (412), restore |
| smoke 6 (final bundle) | `UPLOAD_MAX_MEMORY_MB=1024`, `QUERY_MAX_MEMORY_MB=512`; calibration skipped | 45/45 checks: the same, with the limits on, plus the combined maximum, 9/9 steps (the mixed-type spreadsheet upload took 203 s, the training 28 s, the job 31 s, both queries and four cold-model predictions under 1 s). That phase only checked that concurrent requests succeeded, not that their slots overlapped (corrected below) |
| smoke 7 (after the infrastructure review) | as smoke 6; images by reference with digests, fixed bridge names, the stricter combined maximum | 43 of 48: the combined maximum **not achieved** (the per-user query limit, and continuity measured where it should sum: below), and the backup steps unreadable to the drill and the uploader (`backup.sh` still run as root) |
| smoke 9 (the fixes) | as smoke 7; one account per query loop, the core-window measure; backups as production does them | **48/48**: the combined maximum achieved (the upload and the training held their slots together for 83.1 s, every slot at once for 66.9 s of it, two model loads overlapping in it); `prepare-backups` (70:70 0750, twice), `backup.sh` as postgres (files 70:70 0640), both drills, the upload as uid 10001, a second upload replacing nothing, `restore.sh` as postgres |

Calibration (smoke 5, the mixed-type spreadsheet at the upload limit and the benchmark's largest
query): upload limits 1024 and 768 MiB pass, 640 and 512 answer `422 DATASET_LIMIT_EXCEEDED`;
query limits 512 and 384 MiB pass, 256 and 192 answer `422 QUERY_RESOURCE_LIMIT`. An earlier
run found two wrong answers below the limits, both fixed before smoke 5: the spreadsheet
reported as malformed (a `MemoryError` in the parser) and a 500 at 192 MiB (native code
aborting the child). Every heavy answer was small: 2.7-14 KB for uploads, 5 KB for the query,
23 KB for the training.

The first runs found more, each fixed before the next: nginx's temporary folders not writable
on a read-only root, the emulator out of writable volumes, and a fresh Redis pausing every
admission kind for one lease (30 s), so the first requests after a deployment answered 503 (now
`admission_status open`, run by `deploy.sh` and the smoke, waits out the pause before traffic).

### The AWS preparation, its review, and what the tests show

An independent review of the preparation above found the first deployment unable to start on
an empty host, the IMDS guard behind Docker's own restarts, false passes in A0-A9, and more
(docs/security.md, "Infrastructure review"). The fixes are tested where each can be, and the
limit of each test is stated: a stand-in shows the scripts' logic, not AWS's or the kernel's.

| What | How it is tested | Where |
|---|---|---|
| The first deployment on a host that starts empty | a fake host with nothing but the user data's marker: stateful stand-ins for iptables (the real guard script applies and checks its rules), Docker (which release each container runs; a VIOLATION when a container starts without the guard or `/run/ada`, or when two releases' API and worker run at once) and systemctl; the real `flock`, guard and `ada-install-bundle` | `tests/test_bootstrap.py` |
| An unresolved first deployment | interrupted (killed mid-step), then: the same release resumes; another is refused and the journal kept; `recover` stops every container and only then allows the other release, and again changes nothing; a stop that fails, or leaves a container running, keeps the journal and blocks; a failed cleanup after a failed step too | `tests/test_bootstrap.py` |
| The database as the init script leaves it | the stub answers the completion marker never, or with each of `check-setup.sql`'s own messages, or the check fails to run: refused, nothing dropped; the same file on a real cluster, set up right and then wrong 16 ways | `tests/test_bootstrap.py`, `scripts/verify_database_setup.py` |
| The final PostgreSQL server, not the image's init server | the stub follows the image's start (the init server on its socket only with the marker already there, its shutdown, the final server late or never): nothing is checked or migrated before the final server, a final server that never comes is refused (bounded) and nothing dropped; `wait-final-server.sh` against stand-ins for `pg_isready` and `psql` in real time (through the init server and its shutdown, a late start, each timeout saying what it saw); and on the real image, its init server held open: the marker there before the final server, `check-setup.sql` refusing it, the wait timing out on it and returning only with the final server | `tests/test_bootstrap.py`, `tests/test_wait_final_server.py`, `scripts/verify_database_setup.py` |
| Dry runs | `deploy.sh` (deploy, rollback, recover), `bootstrap.sh`, `stack.sh up` and `ada-install-bundle` with `--dry-run`: every Docker and iptables call is a read, and the state, journal, events, `/opt/ada/current`, units, rules and containers are as before; the bundle installation calls nothing and writes nothing | `tests/test_scripts.py` |
| Switches that fail or are cut off | failure injection at every step (a call fails, an `up` starts one service and fails, the whole script is killed there): a partial start, a failed stop, a failed restart, interruptions while draining, starting, migrating, verifying and installing units, a cut after the commit, an interrupted switch followed by an unclean reboot; never a VIOLATION, the committed state always runs, an interrupted switch blocks everything until `recover` | `tests/test_switch.py` |
| The order of things at boot | the start order the real unit files declare (ada-secrets, Docker with its drop-in, ada-stack); unclean and clean reboots on the fake host in that order; a guard that cannot be applied keeps Docker and the stack down; secrets that cannot be fetched keep them down until they come (a Docker restart with them passes; a host with nothing committed needs none); a missing rule restored and recorded; the IMDS probes failing a release whose metadata service leaks or is blocked, and BROKEN when a probe cannot run (no image, no network, the exec failing); the probe program against a server answering 401 reports a reach | `tests/test_boot_order.py` |
| The user data, then the first deployment, on real paths | the rendered user data run by bash in a throwaway container (`/etc`, `/usr/local/sbin`, `/opt/ada`, `/run/ada`), then `ada-install-bundle` and `bootstrap.sh`, then an unclean reboot through the units in their declared order; only dnf, swap, the plugin's download, systemctl, Docker, AWS and iptables are stand-ins | `tests/fresh_host.py` (validate.sh) |
| Backups under real users, modes and capabilities | each step its own container of the production postgres image, as the user and with the capabilities it has on the instance, on a folder of the Docker host's own file system; also the operator's private download | `tests/permissions_check.py` (validate.sh) |
| Leftovers and the backup bucket's teardown | a scripted AWS CLI: expired or missing credentials, AccessDenied, throttling, a page cut off, a region that is not enabled, a repository that cannot be listed; never "nothing left" or "empty" on an error; the project's alarms left are billable; the policy check's objects go once unlocked, block while locked, and any other key stops it; read-only, never the governance bypass | `tests/test_leftovers.py`, `tests/test_empty_backup_bucket.py` |
| A0-A9 | complete evidence passes; 80 omissions and corruptions and the reviews' 21 and 61 counterexamples each fail, on their criterion, for their reason | `tests/test_acceptance.py`, `tests/test_combined_maximum.py` |
| The collector into the evaluator | the real `run`, `drills`, `browser`, `record` and `evaluate` against a stand-in stack: a complete collection passes; each incomplete one fails its criterion; a configuration that cannot be bound is refused before anything runs | `tests/test_acceptance_contract.py` |

What these tests cannot show, and the pre-flight on the instance must: AWS's evaluation of the
policies, the kernel's and Docker's handling of the guard's rules at a real boot, the probes'
answers from the real metadata service, systemd's own ordering, and everything about 4 GiB.

**The combined maximum on the production images** (the local smoke, Docker Desktop; it shows
the harness, not the 4 GiB size). Smoke 7, the first run of the stricter phase, failed it, and
its measurements showed why: the two query loops reached the per-user limit of 60 queries a
minute after about 30 s (429), and back-to-back queries left a fraction of a second between one
release and the next grant, so "every slot held without a break" never lasted more than 1.2 s
although the upload and the training held their slots together for 46 s with both query slots
busy most of it. The loops now run under one account each, paced under the limit, and the
measure is the core window (the upload and the training together, without a break) and, within
it, the time every slot was held at once, summed across those gaps. Smoke 7 also failed its
backup steps: the smoke still ran `backup.sh` as root, and with the new `umask 027` its files
were root's 0640, which the drill (postgres) and the uploader (uid 10001) could not read; before,
they had been world-readable (umask 022). The smoke now keeps its backups on the Docker host's
own file system and runs every step as production does, with its users.
