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

Current suite: **1748 tests** (unit 1408, API 239, integration 101), 99% branch coverage.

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
