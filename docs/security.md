# Security

> **Status:** threat model and controls. Each control is marked implemented (✅, with the
> area that implements it) or planned. Reviews of each implemented area, and the full
> hardening review (2026-09-28), are recorded at the end of this document.

## 1. Trust boundaries

| Input | Trust level | Why |
|---|---|---|
| HTTP requests | untrusted | anyone can call the API |
| Uploaded files (bytes, filenames, headers, cell values) | **untrusted** | attacker-controlled content |
| User questions | **untrusted** | may contain prompt injection |
| LLM output | **untrusted** | can be wrong, manipulated by injected content, or malformed |
| Environment configuration and secrets | trusted, sensitive | provided by the operator |

## 2. Threats and controls

| # | Threat | Control | Status |
|---|---|---|---|
| 1 | Credential theft / weak password storage | ✅ Argon2id (`pwdlib`, argon2-cffi defaults m=64 MiB, t=3, p=4) with transparent rehash on login when parameters change. Passwords 12–128 chars. Plaintext never stored or logged | implemented |
| 2 | Token forgery / misuse | ✅ JWT HS256, secret ≥ 32 chars from env (`SecretStr`). Algorithm pinned in config and at decode (`none`/HS512 rejected). Required and validated claims: `sub`, `exp`, `iat`, `nbf`, `iss`, `aud`, `jti`, `type`. 30-minute expiry. Deleted or disabled users are rejected even with a valid token | implemented |
| 3 | User enumeration | ✅ Login: identical `401 INVALID_CREDENTIALS` body for unknown email and wrong password; timing equalised by verifying a dummy hash; disabled status revealed only after a correct password. *Registration does reveal that an email exists (`409`); see Limitations* | implemented (registration trade-off: see Limitations) |
| 4 | Brute force | ✅ *Hardening:* failed logins are counted per account and client address (5), per account (20) and per client address (50) in a 15-minute window, and checked **before** the password hash: a blocked attempt answers `429 TOO_MANY_LOGIN_ATTEMPTS` with `Retry-After`, costs no Argon2 work and reads the same for unknown accounts; registration is limited per address (section 6) | implemented |
| 5 | **Broken object-level authorization (IDOR)** | All repository reads are scoped by `owner_id`. Foreign resources return `404` (existence is not revealed). Tests cover cross-user access for every resource. ✅ *Datasets: every dataset repository read takes `owner_id`; cross-user tests cover list, detail, version detail (including pairing one's own dataset id with another user's version id), delete and add-version, and check the owner's data is unchanged afterwards* | implemented |
| 6 | Malicious uploads | ✅ Extension allowlist + declared-MIME check + content sniffing (binary signatures, NUL bytes, strict UTF-8; OOXML structure). Size limit enforced in middleware (declared and streamed) and while spooling. XLSX: zip-bomb limits (entries, total size, ratio), macro (`vbaProject.bin`) and encrypted packages rejected, formulas never evaluated (`data_only`), external links not loaded, XML via **defusedxml**. Row/column limits. Parser errors become 422 without echoing content | implemented |
| 7 | Path traversal via filename | ✅ The client filename is display-only (sanitised: last component, control/format characters removed). Temp files have fixed server names. Object keys come from UUIDs and an enum, and **every storage call re-validates its key** (no `..`, `\`, absolute paths or control characters) | implemented |
| 8 | CSV/formula injection on export | Values starting with `= + - @` are escaped when exported to CSV | planned (no CSV export yet) |
| 9 | **SQL injection / LLM-generated SQL** | ✅ No SQL is accepted from anyone: plans are a typed DSL (enums, `extra=forbid`, strict types); the compiler is the only SQL author, with identifiers from the schema via `quote_identifier` and values as named parameters. Golden-SQL tests plus property tests over generated hostile names and values | implemented |
| 10 | Analytics escaping the sandbox | ✅ Fresh in-memory DuckDB per query over a registered Arrow table; `enable_external_access=false`, extensions off, configuration locked, no disk spill; single-SELECT check (parser + prefix); memory, thread, time, row, column and plan-size limits. App Postgres unreachable. Tests attack it with `COPY`, `ATTACH`, `INSTALL`, `LOAD`, file readers, `glob`, the metadata URL, multi-statements, runaway and memory-hungry queries | implemented |
| 11 | **Arbitrary code execution** | No `eval`/`exec`, no shell, no pickle from untrusted sources. The LLM can only return data, never code that runs | implemented |
| 12 | **Prompt injection** | ✅ *(agent architecture)* Planners can only return an `AnalysisPlan`; every other output (e.g. SQL text) is `PLAN_NOT_STRUCTURED`. Tools are owner-bound with no identity/SQL/code inputs. Plans are validated three times (structure round-trip, schema rules, the engine). The planner's context is bounded metadata. ✅ *LLM integration:* model output parsed strictly into closed models with no SQL/code/identity/secret fields; untrusted text only in allowlisted, JSON-encoded, `<>&`-escaped data blocks; versioned system prompts with data-not-instructions rules; routing through an allowlist that fails closed; grounding check on generated prose with a fact-only fallback. Tests inject "ignore previous instructions", SQL, fake system messages, secret requests and chart/code instructions through column names, values, dataset names and the question, and script a "compromised" model | implemented |
| 13 | Resource exhaustion | Upload size limit, query timeout, row caps, Celery time limits. ✅ *LLM integration:* per-request `LLM_TIMEOUT_SECONDS`, SDK retries ≤ 3 (transient only), planning attempts ≤ 3, one narrative regeneration, per-task output caps (512 / 4,096 / 2,048 tokens) and a 20,000-character answer limit. ✅ *Hardening:* per-user request budgets for uploads, job submissions, direct queries, training and predictions; at most 5 unfinished jobs, 100 datasets and 50 versions per dataset per user; list offsets bounded (section 6) | implemented |
| 14 | Secret leakage | Secrets only via env / SSM. `.env` git-ignored. Log redaction filter. Settings errors never echo input (`hide_input_in_errors`). SQL errors hide bound parameters (`hide_parameters`), and PostgreSQL `DETAIL:` lines (row values) are scrubbed from logged tracebacks. A secret scan is part of every review. ✅ *LLM integration:* `LLM_API_KEY` is a `SecretStr` passed only to the SDK client; provider exceptions are replaced by fixed messages (`from None`), so an upstream error echoing the key never reaches logs or clients (tested); prompts, completions and questions are never logged; SDK/HTTP-client loggers pinned to WARNING | implemented (SSM with the cloud deployment) |
| 21 | **LLM output controlling security decisions** | ✅ User, owner, dataset and version ids, storage keys, connections, keys and authorization come from trusted application state only; the model receives no identifiers and none of its output structures can carry one (tested over the model tree). Architecture tests confine provider SDKs to their modules and forbid data, storage, process and filesystem imports in LLM-facing code | implemented |
| 15 | CORS abuse | Explicit origin allowlist from config. No `*` together with credentials | implemented |
| 16 | Information disclosure in errors | Central exception handlers return `{error: {code, message}}`. Stack traces only in logs. Swagger UI, ReDoc and `/openapi.json` are off with `APP_ENV=production` unless `API_DOCS_ENABLED=true` | implemented |
| 17 | Over-privileged cloud access | IAM roles scoped to a single bucket, repositories and parameters. OIDC for CI. No long-lived keys | planned (cloud deployment) |
| 18 | Public data exposure | Locally: the emulator requires signed requests (credentials are mandatory in Compose; anonymous access is tested to return 403). API responses never include object keys. AWS: S3 Block Public Access, SSE, IAM role scoped to the bucket, short-lived presigned URLs | local: implemented; AWS: planned |
| 19 | Vulnerable dependencies / images | Pinned lockfile, slim base images, non-root containers, ECR scan on push, dependency audit in CI | lockfile, slim non-root images: implemented; CI/ECR scans: planned |
| 20 | Model deserialization | ✅ *ML engine:* models are loaded only from our own MLflow store (never uploaded), in **skops** format (no pickle anywhere in the application, enforced by an architecture test), after checking the file's SHA-256 against the owner-scoped `ml_models` row, with an explicit allowlist of trusted types; a crafted artifact referencing `os.system` is refused even with a matching hash (tested) | implemented |
| 22 | **LLM-driven code or resource abuse in ML** | ✅ *ML engine:* the model only produces an `MLPlan` (enums and column names; no code, class names, imports, hyperparameters or paths, tested over the model tree); `MODEL_REGISTRY` maps enums to classes (no lookup by name); training runs in a separate process killed after `ML_TRAIN_TIMEOUT_SECONDS` with `RLIMIT_DATA` = `ML_MAX_MEMORY_MB`, plus row/feature/candidate/category/matrix/model-size limits; the training process has no network, database or storage access | implemented |
| 24 | **Sensitive data in telemetry** (questions, prompts, completions, rows, predictions, keys sent to a tracing backend) | ✅ *Observability:* the tracing interface carries identifiers only (tested over its fields); metadata passes an allowlist of keys with short, character-restricted scalar values; the adapter never sets observation input/output (architecture test) and installs the SDK `mask`; only our own spans are exported, through a private `TracerProvider`; the user is the internal UUID. Tests assert on the exact exported OTLP payload; a live scan of a local Langfuse found no question, prompt, completion, data value or key | implemented |
| 25 | Observability outage as a denial of service | ✅ *Observability:* exports run on a background thread with a bounded timeout; every trace call is guarded (first failure → one `observability_error` with the exception type, then the trace is inert); misconfiguration falls back to the no-op tracer; tested against SDK exceptions and a local server that is unreachable, rejects credentials, errors, returns garbage or hangs | implemented |
| 26 | **Arbitrary task execution / injection through the job queue** | ✅ *Background jobs:* user input selects a closed `JobType` enum, mapped by a fixed table to one of exactly two registered tasks (no task names, functions or modules from input; no dynamic imports or `getattr` dispatch in the worker, architecture-tested); JSON-only serialisation in both directions (pickle refused); the message is the job id only (tested on the raw broker message); the worker loads everything else from PostgreSQL and object storage and acts for the owner recorded on the job | implemented |
| 27 | **Script injection in the web UI** (dataset names, column names, questions, LLM narratives and chart specs rendered in the browser; token theft) | ✅ *Web UI:* all content is rendered as text by React (lint rules forbid `dangerouslySetInnerHTML`, `eval`, `new Function`); chart specs are data mapped to a fixed set of chart components, unsupported specs degrade to a message; strict CSP from nginx (`default-src 'self'`, no inline scripts or styles, `object-src 'none'`, `base-uri 'none'`, `frame-ancestors 'none'`) plus `nosniff`, `no-referrer`, COOP and a restrictive Permissions-Policy; the token lives in memory and `sessionStorage` only (lint forbids `localStorage`), never in a URL; the bundle has no configuration or secrets (no `VITE_*` variables); nginx runs as a non-root user | implemented |
| 28 | **Runaway language-model cost** (a loop, a script or a stolen account asking questions without end) | ✅ *Hardening:* a per-user daily limit of real-provider calls (`LLM_DAILY_CALL_LIMIT_PER_USER`, default 200), checked at job submission and before every call, so a refused call is never made; fails closed if the counter store is unreachable; never applied to the offline fake provider | implemented |
| 29 | Private responses cached by a browser or proxy (a bearer token, datasets, results) | ✅ *Hardening:* every `/api/` response carries `Cache-Control: no-store` and `Pragma: no-cache` (RFC 6749 §5.1 for the token response) and `X-Content-Type-Options: nosniff` | implemented |
| 27 | Sensitive data in the queue or the jobs table | ✅ *Background jobs:* no question, prompt, completion, plan, row, prediction or credential in task messages or job columns (architecture test over the column names; privacy tests over rows, responses and logs); the question and outcome are objects under the dataset's prefix, deleted with it; Redis publishes no port | implemented |
| 28 | Cross-user job access and duplicate execution | ✅ *Background jobs:* every job read, cancellation and result is owner-scoped in the repository (foreign jobs are `404`); owner, dataset, version and workflow id are immutable (trigger); a job can be claimed once (conditional update, tested with concurrent workers), so redelivery never runs a workflow twice; one model per workflow (unique index) | implemented |
| 29 | Runaway background work | ✅ *Background jobs:* bounded retries of transient failures only; soft time limit between workflow steps, hard limit enforced by reconciliation; every step keeps its own limits (query timeout, training timeout and memory limit, LLM timeout/retries) | implemented |
| 30 | **Markdown or HTML injection in an exported report** (a question, dataset name, cell value or model text that turns into a link, image, HTML or table structure where the report is opened) | ✅ *Web UI:* the report is built in the browser from the stored result; every text from a user, a dataset or the model is put on one line with its Markdown and HTML characters backslash-escaped (line-start heading and list markers too); numbers come from the page's formatters; the SQL is in a fence longer than any backtick run inside it; tested with script, image and link payloads. The report holds no internal ids, LLM call records, prompts or raw plan, and no credentials | implemented |
| 23 | Cross-user model access | ✅ *ML engine:* every `ml_models` read takes `owner_id` (architecture test over the repository); foreign models and datasets return 404 for read, predict and train (tested); MLflow never decides access; rows are immutable (trigger) | implemented |

## 3. Secrets handling rules

- Real secrets live only in a local `.env` (git-ignored) or in AWS SSM Parameter Store.
- `.env.example` contains placeholders only.
- Tests use generated throwaway secrets and the `fake` LLM provider; provider tests use a
  mocked HTTP transport and an obviously fake key. No test calls a real provider; the real
  provider smoke test (`scripts/smoke_llm_workflow.py`) is opt-in and never sees the key
  (the server reads it from `.env`).
- `LLM_API_KEY` exists only in the local `.env`; `docker-compose.yml` passes it by variable
  reference to the **worker only** (with the Langfuse keys), the one process that calls the
  model and traces workflows; the API, `migrate` and `storage-init` never receive it. Settings
  validation does not require the key, the provider factory does, at worker startup.
  `.env.example` leaves it empty.
- MLflow: the API and the worker need only `MLFLOW_TRACKING_URI`; the S3 emulator keys are given
  to the MLflow server only, and its database password is passed as an environment variable
  (never on the command line). Nothing sent to MLflow contains keys, passwords, tokens,
  prompts, LLM output or dataset rows (tested against the tracking request).
- Langfuse: `LANGFUSE_SECRET_KEY` is a `SecretStr`, given only to the SDK client;
  it and the public key, like every Langfuse profile secret (database, ClickHouse, Redis,
  MinIO passwords, salt, encryption key, NextAuth secret, initial user password), exist only
  in `.env`; `docker-compose.yml` references them without defaults and `.env.example` leaves
  them empty. `langfuse-config-check` names missing variables (never values). Tracing
  errors log the exception type only, so an upstream error echoing a key never reaches the
  logs (tested with a key embedded in the exception message).
- Background jobs: `CELERY_BROKER_URL` is a `SecretStr` (it may carry a password), never
  logged by the application; publishing errors log the exception type only. Locally Compose
  builds it without credentials (`redis://redis:6379/0`) because Redis is reachable from the
  Compose network only. The API process no longer calls the LLM or Langfuse (workers do).
- The app refuses to start in `production` if `JWT_SECRET` is missing or too short.

## 4. Security review log

| Date | Area | Scope | Findings | Status |
|---|---|---|---|---|
| 2026-09-24 | Repository | Repository hygiene: `.gitignore` covers `.env`, keys, tfstate and tfvars; `.env.example` has placeholders only; secret scan | No secrets present | ✅ |
| 2026-09-24 | Backend foundation | Config, logging, errors, CORS, containers | DB URL hidden from settings repr; log redaction by key (password/secret/token/api_key/authorization/cookie...); query strings never logged; validation errors do not echo input; 500s return a generic message; readiness logs the exception type only; `X-Request-ID` accepted only if `[A-Za-z0-9._-]{1,64}` (log-injection safe); CORS allowlist, no credentials, wildcard rejected in production; containers non-root; Compose ports bound to 127.0.0.1; secret scan clean | ✅ |
| 2026-09-24 | Authentication | Authentication and authorization | Found and fixed: (a) a too-short or malformed secret would have been echoed in the startup validation error, so settings now hide input; (b) a concurrent duplicate registration raised the unique violation at flush, outside the handler, so it returned 500 instead of 409 (fixed, with a regression test); (c) SQLAlchemy/PostgreSQL error text contained row values (email, password hash), so parameters are now hidden and DETAIL lines scrubbed from logs. Verified: no email, password, token or hash in live API logs | ✅ |

## 5. Known limitations (accepted for now)

| Limitation | Why accepted | Planned |
|---|---|---|
| An attacker can lock one account out of logging in for up to 15 minutes (20 failures from any addresses) | The price of capping guesses spread over many addresses; the owner is not blocked by one guesser's address (5-failure limit per address) | Revisit with second-factor or CAPTCHA flows if accounts are targeted |
| Rate limits fail open when Redis is unreachable (logged as `rate_limit_unavailable`) | An abuse aid must not take the API down; Redis is also the job broker, so an outage is visible anyway | Alert on the log event in production |
| Fixed windows allow up to twice a limit across a window boundary | Simple, atomic, memory-bounded counters | Sliding windows if limits ever need to be exact |
| Registration reveals whether an email exists (`409`) | Avoiding it needs an email-verification flow (outbound email) | Documented trade-off; revisit if email is added |
| No refresh tokens or server-side revocation | Short (30 min) access tokens limit exposure; `jti` is included so a denylist can be added | Revisit in hardening |
| HS256 (shared secret) rather than asymmetric keys | One service both issues and verifies tokens | RS256/EdDSA only if other services need to verify |
| Uploaded CSVs must be UTF-8 (Latin-1/Windows-1252 exports are rejected) | Guessing encodings silently corrupts text | Document; revisit with explicit encoding selection if needed |
| Upload parsing and profiling run inside the API request | Bounded by size/row/column limits; fast for the supported sizes | Could move to a job type if larger uploads are supported |
| Web UI token storage (`sessionStorage`) is readable by scripts in the tab | Bearer tokens keep CSRF out of scope; exposure is limited by the strict CSP and text-only rendering (threat 27) and the 30-minute expiry | httpOnly cookies with CSRF protection are the hardening path |
| Prompts and dataset-derived context are sent to the configured LLM provider | Needed for planning; bounded to schema, profile statistics and ≤ 5 short frequent values per column, never rows or identifiers | Choose a provider/data-processing agreement fit for the data; `AGENT_PLANNER=deterministic` sends nothing |
| The grounding check is lexical (English phrase lists, cannot verify number↔category attribution) | Deterministic and testable; failure mode is the fact-only narrative; grounding outcomes are now visible per trace in Langfuse | Langfuse evaluation scores (later) |
| The LLM limit counts calls, not tokens or money | A call-level cap reliably prevents runaway usage; token accounting depends on each provider's pricing | Langfuse usage/cost dashboards |
| Local MLflow server has no authentication | Bound to 127.0.0.1 and the Compose network; host-header allowlist | With the cloud deployment (auth / private network on AWS) |
| MLflow runs and artifacts are not deleted with their dataset | The app row cascades; MLflow cleanup needs its own job | Hardening (planned) |
| Explicit-plan training (`POST /datasets/{id}/models`) is synchronous inside the API request (separate killable process) | Bounded by `ML_TRAIN_TIMEOUT_SECONDS` and the memory limit; questions that train models run as jobs | Move to the job queue |
| Local Redis has no password or TLS | Not published; reachable from the Compose network only; holds job ids only | Managed Redis with auth + TLS when deployed |
| Cancellation and the soft time limit act only between workflow steps; the hard limit does not stop a stuck worker thread | Each step is bounded on its own; the job's state is made truthful by reconciliation and a late result is discarded (a late ML attempt can still leave an owner-scoped model that the failed job does not reference) | Process-level isolation per job if ever needed |
| The API process still receives the LLM settings (shared settings validation) although only workers call the LLM | Settings are validated identically in both processes | Split API/worker settings when deploying |
| Traces do not contain content, so a trace alone cannot show *what* the model said | Privacy by default; the node, attempt, codes and grounding outcome are usually enough, and the application's own result holds the content | An explicit, access-controlled opt-in only if a real need appears |
| Trace metadata includes the internal user, dataset and workflow UUIDs | Needed for correlation; they are opaque, not personal data | Treat Langfuse access like application-database access |
| The local Langfuse UI has password login (one initial user) and self-signup is not disabled | Bound to 127.0.0.1; local development only | With the cloud deployment (SSO or private network; `AUTH_DISABLE_SIGNUP`) |

### Datasets review (2026-09-25)

| Finding | Fix |
|---|---|
| A workbook with broken XML raised an `xml` `ParseError`, which the open step did not catch, so it would have returned **500** | any failure while opening or reading an untrusted workbook is now a `422` (regression test added) |
| Column headers containing tabs/newlines lost their separators (`First\nName` became `FirstName`) | whitespace is collapsed before control characters are dropped |
| Arrow silently truncated datetimes in `date`/`datetime`-mixed columns (data corruption) | dates are promoted to datetimes first (test added) |
| pydantic-settings reads the environment even in `model_validate`, so test results could depend on the developer's environment | tests clear every settings variable (autouse fixture); this exposed and fixed 6 tests that relied on an ambient `AWS_S3_BUCKET` |
| SeaweedFS runs in allow-all mode if no identity is configured | Compose makes the credentials mandatory; an integration test and the smoke test assert anonymous access is refused |

### Analytical engine review (2026-09-25)

| Finding | Fix |
|---|---|
| DuckDB executes **every** statement in a `;`-separated string | the executor requires exactly one statement (DuckDB's parser) in addition to the compiler never emitting `;` |
| DuckDB's parser reports a rewritten `PRAGMA version` as `SELECT` | the text must also start with `SELECT`/`WITH`; regression test |
| `CREATE TABLE` is permitted in an in-memory sandbox | blocked by the single-SELECT check (test) |
| With a memory cap, DuckDB tried to spill and took ~28 s to fail | `temp_directory=''` disables spilling; fails in ~0.2 s (test) |
| Query errors from DuckDB can quote data | logged by exception type only; clients get a generic `QUERY_EXECUTION_FAILED` |
| `analysis_executed` logs | carry mode, counts, rows and duration only; the live scan found no filter values, dataset values, tokens or passwords |

### Agent workflow review (2026-09-25)

| Finding | Fix |
|---|---|
| `graph.invoke` silently **accepts unknown keys in a dict input** (probed on LangGraph 1.2) | `AnalysisWorkflow.run` always builds a validated `WorkflowState` (`extra="forbid"`); the graph never receives a raw dict |
| Checkpointers **deserialize** state; LangGraph warns that unregistered types will only be blocked in future | `checkpoint_serializer()` builds an explicit allowlist from the state model tree (tested; no "unregistered type" warnings) for any future persistent checkpointer |
| `langchain-core` pulls in the LangSmith client (third-party tracing when enabled by env) | `LANGSMITH_TRACING=false` pinned in Compose; no LangSmith keys anywhere |
| A planner could return SQL text or an object built with `model_construct` (skipping validation) | the planner node requires an `AnalysisPlan` instance; the validator re-validates by round trip (tests for both) |
| Tool inputs could let a model choose whose data to read | tools are bound to the authenticated owner at construction; input schemas have no identity fields (tested) |
| Workflow logs | ids, node, status, durations, counts and error codes only; question text, plan values and results are never logged (tested and verified live) |

### LLM integration review (2026-09-25)

| Finding | Fix |
|---|---|
| Log redaction masks any key containing "token", which would hide LLM usage counts | usage is recorded as `usage{input, output, total}` (Langfuse's shape) instead of weakening the redaction rule; the "no field named like a secret" state test still holds |
| SDK error objects carry the upstream message, request and headers | providers map every SDK exception to a fixed-message `LLMError` raised `from None` (tested with an error body that echoes the key) |
| The `anthropic`, `openai` and `httpx*` loggers log request details at DEBUG | pinned to WARNING in `configure_logging`, whatever `LOG_LEVEL` is (tested) |
| A schema derived for constrained decoding could silently become recursive for mutually recursive models | derivation refuses mutual recursion and recursive fields without an alternative (tests); the strict Pydantic model stays the boundary |
| A truncated answer gave the repair attempt no feedback | truncation now yields an `output_too_long` issue for the repair prompt (test) |
| Workflow and LLM logs (live scan) | contain call metadata only; no question text, prompt, completion, result value or token |

### ML engine review (2026-09-26)

| Finding | Fix |
|---|---|
| MLflow's recommended save path (pickle/cloudpickle) makes loading equivalent to running code | skops serialisation, our own trusted-types allowlist, SHA-256 verification before loading, `Pipeline` type check; architecture test forbids pickle-family loaders |
| `mlflow.sklearn.save_model` inspects the environment (runs `uv export` in a uv project) and can store an input example with dataset rows | explicit pinned requirements; no input example (signature only) |
| The MLflow fluent API keeps a process-global active run (unsafe under concurrent requests) | the explicit `MlflowClient` only (architecture test) |
| OpenBLAS sized its thread pool to the host's 20 CPUs and could not start threads under the training memory limit | native pools capped with threadpoolctl before `RLIMIT_DATA` applies; joblib threading backend in the daemonic training process |
| The official MLflow image runs as root and lacks the PostgreSQL/S3 drivers | a thin local image adds pinned drivers and runs as a non-root user; credentials via environment only |
| A new transitive dependency (`cryptography`, via MLflow) tightened PyJWT's key typing | the `alg=none` test now passes `key=""` (PyJWT's "no key"), behaviour unchanged |
| MLflow 3 enables anonymous usage telemetry to its maintainers by default (it wrote an installation id into the bind-mounted `backend/.config/` during development runs) | `MLFLOW_DISABLE_TELEMETRY=true` and `DO_NOT_TRACK=true` in both images (API and MLflow server); verified `is_telemetry_disabled()`; the generated file was removed |
| API and MLflow logs (live scan) | metadata only; no feature values, predictions, tokens or passwords |

### Observability review (2026-09-26)

| Finding | Fix |
|---|---|
| Framework callback handlers (LangChain/LangGraph) record each node's input and output state, i.e. the question, prompts, rows and answers | not used; the graph reports through explicit, guarded helpers that pass allowlisted metadata only |
| The Langfuse v4 SDK is OpenTelemetry-based: on the global tracer provider it would also export other libraries' spans (e.g. GenAI auto-instrumentation that records prompts) | a private `TracerProvider` and `should_export_span=is_langfuse_span`; architecture tests confine the SDK and OpenTelemetry to `app/observability/` |
| A non-fatal node error code was overwritten with an empty value when the node span ended | fixed (the code is kept), regression test |
| The tracer shutdown in the application lifespan was unguarded, so a failing tracing backend broke application shutdown | guarded and logged as `observability_error`; tested with an exploding tracer |
| SDK and OpenTelemetry debug loggers can print span payloads and request details | `langfuse` and `opentelemetry` loggers pinned to WARNING like the other SDK loggers |
| The official self-host compose file has `CHANGEME` defaults for every secret and publishes the database, ClickHouse, Redis and MinIO ports | no defaults (a config-check service refuses to start the stack until all are set, naming only the missing variables); only the web UI is published, on 127.0.0.1; an own database, not the application's |
| Langfuse sends anonymous usage telemetry to its maintainers by default | `TELEMETRY_ENABLED=false` on web and worker |
| The Langfuse server stores the public key as a span attribute and sets `service.name=unknown_service` | the public key is not a secret; `service.name` is now set explicitly |
| API and Langfuse logs, stored observations (live scan) | identifiers, codes, counts, timings and token usage only; no question, prompt, completion, data value, prediction, password or key |

### Background jobs review (2026-09-26)

| Finding | Fix |
|---|---|
| A job needs the user's question, but the question must not enter the queue or the jobs table | stored as an object next to the dataset (deleted with it); the message and the row hold identifiers only |
| At-least-once delivery could run a workflow twice (duplicate MLflow runs, models, traces) | single conditional claim; duplicate deliveries exit; attempts that reached training are never retried; unique `ml_models.workflow_id` |
| The `ml` queue was bound to the `analysis` exchange (default-exchange behaviour), so every message would have reached both queues (seen in the worker's start-up banner) | one direct exchange and routing key per queue; tested on the in-memory broker (the other queue stays empty) |
| An `analysis` job whose question is predictive would have started ML training | the job type restricts the workflow's routes (`JOB_TYPE_MISMATCH` before any data is read) |
| Publishing inside the request blocked for ~16 s with the broker down (reconnect attempts) | publish after the response; failures leave the job queued for reconciliation |
| Celery's CLI reset the root log level (application events vanished) and its own INFO records carry task arguments | the application configures worker logging itself (same JSON format and redaction); `celery`/`kombu`/`amqp` loggers pinned to WARNING |
| Prefork workers cannot start the killable training process (daemonic children) | threads pool; limits moved to the job layer (documented in ADR-028) |
| Logs and responses (live scan) | job ids, workflow ids, task ids, codes, durations only; no question, token, password or broker credential |

### Web UI review (2026-09-28)

| Check | Result |
|---|---|
| Untrusted text in the browser (dataset and column names, questions, narratives, error messages) | rendered as text only; `dangerouslySetInnerHTML`, `eval` and `new Function` are lint errors, and lint runs in the image build |
| Backend chart specs | treated as data: the chart type selects one of six fixed components and columns must exist in the result; anything else renders a message; an error boundary contains rendering failures |
| Token handling | memory plus `sessionStorage` under one key; cleared on logout, on any 401 (except a failed login) and at expiry; never in a URL or a log; `localStorage` is a lint error. The browser smoke test checks the URL and that storage is empty after logout |
| Content Security Policy and headers | checked live on the served page and on SPA deep links; the browser smoke test fails on any CSP violation or console error, and none occurred over the full flow |
| Secrets in the bundle | the UI reads no build-time configuration (no `VITE_*` variables); a scan of the built files found no key, secret or credential names |
| Error display | the backend's message and request id only; raw bodies, HTML error pages and stack traces are never shown; `503 JOB_RESULT_UNAVAILABLE` has a fixed message |
| Transport and origin | same origin through the nginx `/api` proxy, so the API's CORS allowlist is not widened; nginx runs as uid 101 with `server_tokens off`; the port is published on `127.0.0.1` only |

### Hardening review (2026-09-28)

A review of the whole backend and UI against the threat table above: authentication and JWT
handling, ownership of datasets, versions, jobs, results and models, input and upload
validation, storage keys, the SQL/DuckDB boundary, plan validation, prompt injection, CORS and
headers, errors and logs, secrets, and the Redis/Celery task path.

| Finding | Fix |
|---|---|
| No protection against password guessing or registration floods | login throttle and registration limit (threat 4, section 6), tested end to end, including a spoofed `X-Forwarded-For` |
| No per-user limits on expensive operations (uploads, jobs, synchronous training, queries, predictions) and no quotas (unfinished jobs, datasets, versions) | request budgets and quotas (section 6) |
| Runaway language-model cost possible with a real provider | per-user daily call limit (threat 28) |
| An `offset` past 2^63 on list endpoints reached PostgreSQL (`bigint out of range`) and answered 500 | offsets bounded (`<= 1,000,000`, larger is a 422); regression test on all three list endpoints |
| API responses, including the login token, carried no `Cache-Control` | `no-store` / `no-cache` / `nosniff` middleware (threat 29) |
| The UI showed a generic message for every 429 | the server's client-safe message and wait time, titled by code |
| Confirmed, no change needed | owner scoping on every repository read (cross-user tests); JWT algorithm pinned, all claims required; timing-equalised login; uploads sniffed, size-limited in middleware and while spooling; storage keys re-validated; no SQL from any client or model (compiler with bound parameters); plan, route and narrative outputs validated strictly; untrusted text only in data blocks; job payloads are ids only, JSON-only serialisation; errors never echo input; logs carry ids and codes only (the new rate-limit and usage events carry no email or address; counter keys are hashes) |

## 6. Rate limits and quotas

Design: [ADR-030](decisions.md#adr-030-abuse-protection-shared-counters-in-redis-quotas-in-postgresql-a-per-user-llm-limit).
Every limit is a setting (`.env.example`), and `0` disables one; `RATE_LIMIT_ENABLED=false`
disables all rate limits (not the quotas or the LLM limit).

| What | Default | Key | Answer when exceeded |
|---|---|---|---|
| Failed logins per account + client address | 5 / 15 min | hashed email + address | `429 TOO_MANY_LOGIN_ATTEMPTS`, `Retry-After` |
| Failed logins per account | 20 / 15 min | hashed email | same |
| Failed logins per client address | 50 / 15 min | hashed address | same |
| Registrations per client address | 10 / hour | hashed address | `429 RATE_LIMITED`, `Retry-After` |
| Uploads per user | 30 / hour | user id | same |
| Job submissions per user | 10 / minute | user id | same |
| Direct queries (`/query`) per user | 60 / minute | user id | same |
| Explicit-plan training per user | 10 / hour | user id | same |
| Predictions per user | 60 / minute | user id | same |
| Unfinished (queued + running) jobs per user | 5 | PostgreSQL count | `429 TOO_MANY_ACTIVE_JOBS` |
| Datasets per user; versions per dataset | 100; 50 | PostgreSQL count | `409 DATASET_QUOTA_REACHED`, `409 DATASET_VERSION_QUOTA_REACHED` |
| Real-provider LLM calls per user per UTC day | 200 | user id + date | `429 LLM_USAGE_LIMIT_EXCEEDED` at submission; a job that reaches it fails with that code, or, for the summary, falls back to the fact-only narrative |

* **Where counters live:** in the Redis that already is the Celery broker (key prefix `ada:`),
  shared by every API process and worker. Without a Redis broker (tests, a single process) an
  in-process store with the same semantics is used.
* **Client address:** the socket peer, unless it is one of `API_TRUSTED_PROXIES`; then the
  right-most `X-Forwarded-For` entry that is not itself a trusted proxy (nginx appends the
  address it saw). A client-supplied header is never trusted by itself (tested). Behind a
  load balancer, set `API_TRUSTED_PROXIES` to its address; otherwise every client shares the
  proxy's address for the per-address limits.
* **Order:** authentication first (an anonymous request is a 401, never a 429), then the budget;
  the login throttle runs before the password is verified.
* **Failure modes:** rate limits fail open (logged); the LLM limit fails closed
  (`LLM_USAGE_UNAVAILABLE`, retried like other transient failures).
