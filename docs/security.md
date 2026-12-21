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
| 17 | Over-privileged cloud access | IAM roles scoped to a single bucket, repositories and parameters. No CI identity in AWS: the owner's short-lived `aws login` session (ADR-037). No long-lived keys | planned (cloud deployment) |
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
| 31 | **Memory exhausted by overlapping heavy operations** (many uploads, queries or trainings at once, from one user or many, through the API and the workers) | ✅ *Admission control* (`app/core/admission.py`, sections 6 and 7): training, upload processing and queries each hold one of a few slots shared by every process (Redis), so no more heavy steps of a kind run at once than it has slots; how much memory each one holds is bounded only as far as its own limits reach (section 8). It fails closed: without Redis nothing heavy starts (no local fallback); the heavy steps run in child processes that are killed when their slot can no longer be confirmed, before another process can take it; when Redis loses or changes its state (data lost, a kind's key deleted, a restart, a restored copy), that kind's admissions pause for one lease. A request waits up to 30 s (5 s when Redis is unreachable), then `503 SERVER_BUSY` with `Retry-After`; a job waits up to 10 min and stops when cancelled. Production refuses the memory store, switched-off admission and inline steps. Tested with real child processes and the real Redis: unreachable, cut off, lease lost, state lost, rolled back or written by another server, an accidental overlap of two versions (upgrades are drained), crashed parent, cancellation, a child stalled mid-answer | implemented (memory: see section 8) |
| 32 | **Over-privileged database access** (an injected or buggy request changing the schema, reading another service's data) | ✅ *Database:* in production the API and workers connect as `ada_app` (rows only: no DDL, no TRUNCATE, no other database), migrations as `ada_migrator`, MLflow as `ada_mlflow` in its own database; `PUBLIC` has no rights; connection limits per role ([database.md](database.md)); verified in a throwaway cluster by `scripts/verify_database_setup.py`. The development stack keeps one owner role | implemented (production configuration; deployed with AWS) |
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
  `.env.example` leaves it empty. On the AWS host the same holds: the key is a SecureString
  parameter (`scripts/aws/set-llm.sh`, typed at a prompt that does not echo it), and
  `fetch-secrets.sh` writes it into `/run/ada/llm.env`, which only the worker's `env_file` lists.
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

### Secrets on the host

On the AWS host the secrets come from SSM Parameter Store into tmpfs (`/run/ada`, root-only
files), never into an image, the user data, Terraform state, a log or the repository
([aws.md](aws.md#5-secrets)). They do **not** stay off the disk altogether: Docker copies every
container's environment, the `env_file` values included, into its configuration under
`/var/lib/docker/containers/<id>/` (root only), on the encrypted root volume, for as long as the
container exists; PostgreSQL keeps the roles' password hashes in its data volume. Root on the
host, and anything allowed to use Docker (`docker inspect`), can read them; on this host that is
root and the SSM sessions. Secrets passed as files (the `_FILE` convention) instead of
environment variables would keep them out of Docker's configuration: not done, since the gain is
small while root can read `/run/ada` too.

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
| While Redis is unreachable, rate limits and the login throttle count in each API process (`counter_store_unavailable`): with N API processes a budget allows up to N times as much, and the counts start from zero when the outage begins | An abuse aid must not take the API down, nor fail open; a request waits for Redis 0.25 s at most and then not at all for 10 s; Redis is also the job broker, so an outage is visible anyway | Alert on the log event in production |
| After every Redis restart (and whenever a kind's state is lost or changed), that kind admits nothing for one lease (30 s): a request that arrives then waits and may answer `503 SERVER_BUSY` (the drill's first upload after a restart did, after 30 s); jobs wait it out | Without it, a restarted or restored Redis could admit beside holders it no longer knows about; the pause is the price of failing closed | Alert on `admissions pause` in the Redis log; restart Redis only when needed |
| Memory limits do not cover every allocation of the heavy steps, nor the API and worker processes themselves (section 8) | Admission bounds how many heavy steps run at once; the steps' own limits cover their largest parts; the whole stack was measured in the production-like benchmark | Measure combined workloads on the target 4 GiB server before calling memory safe |
| Off-server backups (a bucket of their own, Object Lock, the restore operator role) and the IMDS guard are implemented and checked locally only; AWS's own enforcement is unverified ([aws.md](aws.md#13-before-g1-and-g2-and-what-only-aws-can-show)) | Nothing is created in AWS without the owner's approval | At the pre-flight, before A0-A9 |
| Fixed windows allow up to twice a limit across a window boundary | Simple, atomic, memory-bounded counters | Sliding windows if limits ever need to be exact |
| Registration reveals whether an email exists (`409`) | Avoiding it needs an email-verification flow (outbound email) | Documented trade-off; revisit if email is added |
| No refresh tokens or server-side revocation | Short (30 min) access tokens limit exposure; `jti` is included so a denylist can be added | Revisit in hardening |
| HS256 (shared secret) rather than asymmetric keys | One service both issues and verifies tokens | RS256/EdDSA only if other services need to verify |
| Uploaded CSVs must be UTF-8 (Latin-1/Windows-1252 exports are rejected) | Guessing encodings silently corrupts text | Document; revisit with explicit encoding selection if needed |
| Upload parsing and profiling run during the API request (in a separate, killable process) | Bounded by size/row/column limits and an upload slot; fast for the supported sizes | Could move to a job type if larger uploads are supported |
| Admission control's guarantees hold for one Redis on the same server as the API and workers (section 7); a Redis with replication and failover (ElastiCache) can lose acknowledged leases | The deployment design is a single server with a local Redis (AOF on) | Revisit before moving Redis off the server |
| Web UI token storage (`sessionStorage`) is readable by scripts in the tab | Bearer tokens keep CSRF out of scope; exposure is limited by the strict CSP and text-only rendering (threat 27) and the 30-minute expiry | httpOnly cookies with CSRF protection are the hardening path |
| Prompts and dataset-derived context are sent to the configured LLM provider | Needed for planning; bounded to schema, profile statistics and ≤ 5 short frequent values per column, never rows or identifiers | Choose a provider/data-processing agreement fit for the data; `AGENT_PLANNER=deterministic` sends nothing |
| The grounding check is lexical (English phrase lists, cannot verify number↔category attribution) | Deterministic and testable; failure mode is the fact-only narrative; grounding outcomes are now visible per trace in Langfuse | Langfuse evaluation scores (later) |
| The LLM limit counts calls, not tokens or money | A call-level cap reliably prevents runaway usage; token accounting depends on each provider's pricing | Langfuse usage/cost dashboards |
| Local MLflow server has no authentication | Bound to 127.0.0.1 and the Compose network; host-header allowlist | With the cloud deployment (auth / private network on AWS) |
| MLflow runs and artifacts are not deleted with their dataset | The app row cascades; MLflow cleanup needs its own job | Hardening (planned) |
| Explicit-plan training (`POST /datasets/{id}/models`) is synchronous inside the API request (separate killable process) | Bounded by `ML_TRAIN_TIMEOUT_SECONDS` and the memory limit; questions that train models run as jobs | Move to the job queue |
| Local Redis has no password or TLS | Not published; reachable from the Compose network only; holds job ids only | Managed Redis with auth + TLS when deployed |
| Cancellation and the soft time limit act between workflow steps, and within the heavy steps (training, queries), whose child process is killed within 2 seconds; the hard limit does not stop a stuck worker thread elsewhere | Each step is bounded on its own; the job's state is made truthful by reconciliation and a late result is discarded (a late ML attempt can still leave an owner-scoped model that the failed job does not reference) | Process-level isolation per job if ever needed |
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

### Admission and recovery review (2026-10-22)

An independent review of admission control, the database setup and the web client's session
handling.

| Finding | Fix |
|---|---|
| Redis unreachable: each process fell back to its own slots, so the bound no longer held across processes | No fallback: nothing is admitted without Redis; requests answer 503 after 5 s, jobs fail `SERVER_BUSY` after their wait; production refuses the memory store and switched-off admission (section 7) |
| A lost lease was only logged: the operation went on while another process could take the slot | Heavy steps run in child processes killed when the lease cannot be confirmed, before it can run out; a marker key pauses admissions for one lease after Redis loses its data; children die with their parent (section 7) |
| Training read and prepared the data in the API process, and queries read the Parquet copy there, outside what a kill could stop | Both moved into the child process with the fitting and the execution |
| Found by the failure drills: a Redis call can block longer than its socket timeouts (about 3 s per call to a Redis container that is gone), and the renewal's deadline was checked only between calls (revoked 21.5 s after the grant instead of 20 s) | Every store call on its own thread, waited for only until the caller's deadline: revoked at 20.0 s in the drill; a request's admission gives up after 5.0 s |
| A job's cancellation was not checked before its first attempt or right after it got a slot | Checked at both points; a slot granted to a cancelled job is returned |
| A model download that took too long made every waiting request download the model again | Waiters answer `503 ML_TRACKING_UNAVAILABLE`; one new download may replace a stuck one ([ml-pipeline.md](ml-pipeline.md)) |
| The application role could write the migration version table | Write rights taken back after every migration run ([database.md](database.md)) |
| A failed restore left a half-filled database the application could open; backups were checked only for readability; retention could delete every backup | Restores in one transaction into a database nobody may connect to until its row counts match; backups carry a row-count manifest from their own snapshot and checksums, a restore drill in a throwaway server, retention that keeps the newest verified and complete backups ([database.md](database.md)) |
| A 401 for a request sent before logging out and in again ended the newer session | Each request remembers the session it was sent with; a 401 ends only that one ([frontend/README.md](../frontend/README.md)) |

### Production safety review (2026-10-22, second round)

A second independent review of the same areas, after the fixes above.

| Finding | Fix |
|---|---|
| The marker key caught a Redis that lost all its data, but not one restarted with older data, a restored or rolled-back copy, or one kind's key deleted | Each kind's state is one hash with no expiry, recording the `run_id` of the Redis server that wrote it; a missing hash or another server's pauses that kind for one lease, and the old holders whose leases are missing are stopped first (tested: lost, deleted, rolled back, another server) |
| During an upgrade, processes of the previous version would not see the new slots, nor the new ones theirs | Holders are also written into the previous version's set, and its holders are counted (tested with the previous version's script). Later narrowed: this only bridges an accidental overlap; upgrades are drained and two versions at once are not supported (section 7) |
| Calls to an unreachable Redis could pile up threads without limit, and a slot granted after its caller had given up stayed taken until its lease ran out | At most 16 store calls in flight per process (beyond: unreachable, nothing admitted); a late grant is returned as soon as it arrives |
| A child that stopped half-way through its answer blocked the parent's read, past revocation, cancellation and time limits | The answer is read in pieces between those checks, and capped (64 MiB; a training's at four times `ML_MAX_MODEL_MB` plus 64 MiB): a stalled child is killed and reaped within the usual bounds, an oversized answer is refused unread (tested) |
| Model downloads that kept hanging could each be replaced, without bound | At most `ML_MAX_MODEL_LOADS` (2) loads at once per process, hanging ones included ([ml-pipeline.md](ml-pipeline.md)) |
| Upload and query children had no memory limit of their own; admission was described as bounding memory | Optional `UPLOAD_MAX_MEMORY_MB` and `QUERY_MAX_MEMORY_MB` (off by default, tested); the claim corrected and what is not covered listed (section 8) |
| Rate limits failed open during a Redis outage, and a hanging Redis cost every counter call up to its socket timeouts or longer (a login makes six) | A call waits 0.25 s at most, then Redis is not asked for 10 s; meanwhile limits count in the process (tested: logins stay fast and throttled while Redis hangs). The LLM limit still fails closed, after 1 s at most |
| A restore went ahead without checksums or a manifest; two backups in one second shared a name; a stale `.verified` counted for retention | Both required unless `--allow-unverified`; unique names and one backup at a time per folder; a marker counts only for the files it verified ([database.md](database.md)) |
| Overlapping logins, a logout during a login, or a failed `/auth/me` could leave the wrong session or a session without a user | Each attempt goes on only while it is the latest; a failed `/auth/me` ends the session it saved (tested with answers in every order) |
| The instance role could read and delete the backups it uploaded | Backups in a bucket of their own, where the role can only add objects; versioning, Object Lock, explicit denies and an operator role for restores ([aws.md](aws.md); a design, nothing created) |

### Infrastructure review (2026-10-23)

An independent review of the AWS preparation (implemented and checked locally only; nothing
provisioned). Every fix is tested on a fake host that starts empty, with failure injection, and
where Linux itself decides (modes, capabilities) in real containers ([testing.md](testing.md#the-aws-preparation-its-review-and-what-the-tests-show)).

| Finding | Fix |
|---|---|
| The first deployment needed `/run/ada` and the IMDS guard, which only a deployed release's units provided | `bootstrap.sh` establishes them itself, in order, under the lock and a journal; the units are installed only after verification ([aws.md](aws.md#8-a-new-host-and-every-boot)) |
| The IMDS guard ran after Docker, which restarts containers as it starts (every boot), and lived in a release | A host-level guard in the raw table, installed by the user data, applied by Docker's own unit before every start (fail closed), checked every minute; IMDSv2 token probes from allowed and denied containers ([aws.md](aws.md#3-network-and-access)) |
| Backups and drills worked only where Docker Desktop ignores file modes | The volume is postgres's (0750, files 0640), prepared with the capabilities it needs; the uploader reads through a group; the operator's drill copies a private download as root with four capabilities; checked under real users and capabilities |
| A rollback could start the old release beside a part of the new one, ran migrations, and a failed stop or an interrupted switch left the host unknown; the state was committed before the host units | Every way back drains first; rollbacks never migrate; a journal blocks everything until `recover` (also at boot); the lock comes before the state; the state is committed last, in one rename |
| A release was a mutable reference: a retry failed on immutable tags, and a rollback depended on the current commit | A release is its four digests, recorded on the host; retries push nothing; rollback, recover and status need no build, registry or commit |
| The combined maximum passed on concurrent requests that never held their slots together | Slot and model-load intervals from the logs; every slot held at once, with overlapping loads, or the phase fails |
| A0-A9 could pass on missing or corrupted evidence | Every file bound to one run, one release and its digests; each criterion derived from recorded values; omitted, malformed or foreign evidence fails (tested case by case) |
| `leftovers.sh` turned AWS errors into "nothing left" | Every check must answer; any error is UNKNOWN and the result INCOMPLETE |
| The restore role required an MFA key that Identity Center sessions never carry; session ARNs were accepted where they never match | The identity type is a setting (IAM users with MFA, or Identity Center's permission-set role); ARNs validated |
| The Object Lock bucket had no safe way to be emptied after its retention | `empty-backup-bucket.sh`: nothing while a version is locked, never the governance bypass, errors stop it |
| The reviewer approved before seeing the image scans | The release job (no reviewer) scans and lists the findings; the deploy job waits for approval |
| Documentation said container secrets never reach the disk | Corrected: Docker keeps container environments in its configuration (section 3) |

### Infrastructure review, second round (2026-10-23)

A second independent review of the same preparation, after the fixes above. Each finding is
reproduced by a test before the fix ([testing.md](testing.md#the-aws-preparation-its-review-and-what-the-tests-show)).

| Finding | Fix |
|---|---|
| A0-A9 could still pass on incomplete evidence: a run without some workloads, counters that could not be read taken as zero, the replacement after the API's crash judged by a heuristic, a release identity checked in part | The workloads are an explicit list that must be there exactly, each ok and inside the run; an unreadable `/proc/vmstat` counter is missing telemetry; the crash drill reads the lease's expiry from Redis right after the kill and judges the replacement against it; the whole release identity (run, tag, image digests, host bundle, the images running) is checked; every counterexample is a test |
| An interrupted first deployment could be overwritten by another release, and a failed cleanup cleared its journal | The journal is never overwritten: only its own release resumes it; another one waits for `recover`, which stops every container of the stack first; a failed stop keeps the journal and blocks |
| The database was accepted by its role and database names | The init script's completion marker, then `check-setup.sql` (attributes, memberships, owners, privileges, effective settings), verified against a real cluster set up right and wrong |
| The backup bucket's teardown did not know the policy check's objects | `postgres/_policy-check/<stamp>-<id>` goes with the backups once unlocked; anything else stops it |
| The project's alarms left after teardown read as no cost | `leftovers.sh` counts `ada-*` alarms as billable |
| A denied IMDS probe that never ran read as denied | Each probe reports whether it ran and what it reached; one that did not run is BROKEN |
| After a reboot without secrets, Docker and the stack started anyway | `ada-secrets-gate` in Docker's unit holds Docker back on a committed host without `/run/ada`; `ada-secrets` retries and starts both |
| The dry run pulled a bundle and was undocumented | It pulls, starts, records and commits nothing; its lock and reads are documented |

### Infrastructure review, third round (2026-10-23)

A third independent review accepted the deployment fixes and the interrupted first deployment,
and found the acceptance evidence still open to false passes and the database's first start
racing the image's init server. Each counterexample was reproduced first (against the code as
it was), then fixed ([testing.md](testing.md#the-a0-a9-harness)).

| Finding | Fix |
|---|---|
| Host samples with repeated, unordered or invalid timestamps, or not covering the run's ends, passed (90 samples at one moment in a 100 s run did); a swap-in rate without a pair of samples read as zero | One strictly ordered series of strict-JSON samples inside the run, covering the measured run and the every-slot window with their ends (no 5 s gap, 0.9 and 0.8 a second); the swap-in rate from real pairs 5-10 s apart, or not measured (fail) |
| Null or mistyped OOM and restart counters read as "none" | Exact schema: a count, or true or false, for each of the six services; anything else is unknown and fails A2; the collector records an unread counter as null, never 0 or false |
| Null, string or malformed phase entries beside the 17 were skipped | Every entry checked before use and reported; the manifest is exactly the 17 phases, in order, one after another |
| The expected concurrency came from the settings file, not what the containers ran; the model loads were capped at two | The api's and worker's effective settings (the app's own get_settings(), in each container), their image by digest, bound to the settings file and constant through the run; refused before the run otherwise; the combined maximum and the drills use that capacity, the loads exactly as many as the release allows |
| The first deployment could check the database, or migrate, on the image's temporary init server (socket only), and refuse a volume that was fine | `wait-final-server.sh` waits (bounded) for the final server over TCP; the production health check asks over TCP; `check-setup.sql` refuses the init server; shown on the real image with its init server held open |
| The collector and the evaluator were only tested apart | A contract test runs the real `run`, `drills`, `browser`, `record` and `evaluate` against a stand-in stack |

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
  in-process store with the same semantics is used. A call to Redis is waited for at most
  0.25 s, with at most 8 in flight per store (`app/core/counters.py`): a hanging Redis cannot
  hold up a request or pile up threads.
* **Client address:** the socket peer, unless it is one of `API_TRUSTED_PROXIES`; then the
  right-most `X-Forwarded-For` entry that is not itself a trusted proxy (nginx appends the
  address it saw). A client-supplied header is never trusted by itself (tested). Behind a
  load balancer, set `API_TRUSTED_PROXIES` to its address; otherwise every client shares the
  proxy's address for the per-address limits.
* **Order:** authentication first (an anonymous request is a 401, never a 429), then the budget;
  the login throttle runs before the password is verified.
* **Admission control** (not a per-user limit): the memory-heavy operations of all users
  share a few slots, by kind: `ADMISSION_TRAINING_SLOTS` (1: explicit training and the
  training step of ML jobs), `ADMISSION_UPLOAD_SLOTS` (1: parsing, Parquet, profiling) and
  `ADMISSION_QUERY_SLOTS` (2: direct queries and analysis jobs' execution). A request waits for
  a slot at most `ADMISSION_REQUEST_WAIT_SECONDS` (30), then answers `503 SERVER_BUSY` with
  `Retry-After` (an invalid plan is rejected before it takes a slot); a job waits
  `ADMISSION_JOB_WAIT_SECONDS` (600) and stops waiting when it is cancelled. Slots are leases in
  Redis renewed by their holder (`ADMISSION_LEASE_SECONDS`, 30): a crashed process's slot frees
  itself. A thread holds one slot at a time, so slots cannot deadlock. Without Redis nothing
  heavy is admitted (section 7). Slots carry no user data. Fairness between users is not
  guaranteed (the per-user budgets above limit how much one user can submit).
* **Failure modes:** when a Redis call fails or takes too long, rate limits and the login
  throttle count in the API process instead and do not ask Redis again for 10 s; then one
  request checks whether it is back (`counter_store_unavailable`, `counter_store_recovered`).
  These counts are weaker than the shared ones: each process counts alone (N processes allow
  up to N times a budget), and they start from zero when the outage begins. The LLM limit
  fails closed (`LLM_USAGE_UNAVAILABLE` after at most 1 s, retried like other transient
  failures).

## 7. Admission control: what it guarantees, and where that ends

Code: `app/core/admission.py` (slots, leases, revocation) and `app/core/isolation.py` (the
child processes). Tests: `tests/unit/test_admission.py` (a clock that only moves when the code
waits: every timing below is checked exactly), `tests/unit/test_isolation.py` (real child
processes) and `tests/integration/test_admission_redis.py` (the real Redis).

**What is protected.** The memory-heavy part of each operation runs in a child process forked
from a fork server, and only while it holds a slot: for training, reading the columns,
preparing and fitting; for an upload, parsing, the Parquet copy and profiling; for a query,
reading the columns and executing. The parent only downloads, stores files and writes rows.
Production (`APP_ENV=production`) refuses `ADMISSION_ENABLED=false`, `ADMISSION_STORE=memory`
and `ML_ISOLATION` or `DATA_ISOLATION` set to `inline`.

**Lease rule.** A holder renews every third of its lease (10 s of 30 s) and counts its lease
from the start of its last confirmed renewal, which is never later than the expiry Redis
stored. When only a third of the lease (10 s) is left without a confirmation, or a renewal
finds the lease gone, the slot is revoked: the parent kills the child with SIGKILL (checked
every 50 ms), waits until it has exited, and the operation answers `SERVER_BUSY`. The parent
reads a child's answer in pieces, between these checks: a child that stops half-way through
its answer is killed and reaped like any other, and an answer longer than its cap is refused
unread. Another
process can take the slot only once Redis has let the lease run out, 10 s later at the
earliest. Every call to Redis runs on its own thread and is waited for only until the
caller's deadline: a call can block longer than the socket timeouts (resolving the name of a
Redis container that is gone took about 3 s per call in the failure drills), and a renewal that
has not answered by the stop time counts as unconfirmed, so it cannot delay the kill. If the
step is still running when the lease can run out, `admission_stop_overdue` is logged at
CRITICAL.

**Under these conditions no more heavy steps of a kind run at once than it has slots** (one
Redis, on the same server as the API and workers, with AOF persistence as configured; every
process with the same `ADMISSION_LEASE_SECONDS`), in each of these cases, all tested:

| Situation | What happens |
|---|---|
| Redis unreachable before admission | Nothing is admitted. A request answers `503 SERVER_BUSY` after 5 s; a job keeps trying for its wait (600 s), checks cancellation every 2 s, then fails `SERVER_BUSY` (not retried) |
| A holder cut off from Redis while others still reach it | Its step is killed 20 s after its last confirmed renewal; Redis lets the lease run out at 30 s; only then is another holder admitted (tested: the child was gone before the other admission, which came after the lease on Redis's clock) |
| A short outage | Renewals retry every second; within 20 s the lease is confirmed again and the step continues |
| A Redis restart with its data (AOF) | The restarted server has a new `run_id`, so the first acquisition or renewal of each kind starts a one-lease pause; a holder whose lease survived renews and goes on. Drill on the production-like stack: the training went on and finished (not revoked), Redis logged the pause, and a job asking for the slot right after the restart was admitted 37 s later, after the pause and after the training returned the slot |
| The lease found gone (expired, removed) | The step is killed at the next renewal, at most 10 s later |
| Redis lost or changed its state (started without its data or with older data, flushed, a kind's key deleted or evicted, a restored or rolled-back copy, a promoted replica) | Each kind's state (`ada:admission:v2:{kind}`, a hash with no expiry) records the `run_id` of the Redis server that wrote it. Found missing or written by another server, the first acquisition or renewal rewrites it and no slot of that kind is granted for one lease. Every old holder whose lease is gone fails its renewal within 10 s and its step is killed, all before the pause ends; a holder whose lease survived keeps it (tested with the real Redis and a real child process) |
| Processes of the previous version and of this one at once | Not a supported way to upgrade: upgrades are drained (every API and worker process of the running release stops, `admission_status wait-drained` sees no lease left, then the new release starts: `infrastructure/aws/bin/deploy.sh`), and recovering Redis's state while two versions run is not supported. The bridge only keeps an accidental overlap from admitting beyond the slots: holders are also written, prefixed `v2:`, into the previous version's sorted set (`ada:admission:{kind}`), and that set's holders are counted (tested with the previous version's script). `admission_status cleanup-legacy` removes the previous layout's keys once nothing holds a lease |
| Many Redis calls blocked at once | At most 16 per process; beyond that a call is not started and counts as Redis unreachable: nothing is admitted on it |
| The API or worker process crashes | Its children die with it: each child asks the kernel for SIGKILL when the fork server exits, and the fork server exits once no process holds its "alive" pipe (each child lets go of its copy after that request). Tested by SIGKILL of a parent. The slot frees itself after the lease |
| A job cancelled or past its deadline during a heavy step | The child is killed within 2 s; the job ends `JOB_CANCELLED` or `JOB_TIMED_OUT` |
| A job cancelled before, or just as, it gets a slot | It does not start (checked before the first attempt and right after admission); the slot is returned |
| A grant whose reply was lost, or that arrives after its caller gave up | Retried with the same token: the same slot, never two; a request that gives up returns it at once, and a grant that arrives later is returned as soon as it arrives |

**Where the guarantee ends** (none of these weakens the rule above for the deployment design,
but they are not covered):

* **A process that cannot be killed.** SIGKILL cannot be ignored, but a process stuck in
  uninterruptible kernel I/O does not exit until the I/O ends; logged at CRITICAL
  (`isolated_step_not_stopped`, `admission_stop_overdue`). Production should alert on both.
* **Light work is not killed.** Downloading the version's Parquet copy, storing files, MLflow
  logging and database writes go on after a revocation; they hold little memory.
* **Clocks.** Leases are timed by the Redis server's wall clock. A jump of that clock can end
  leases early: overlap until the holders' next renewal (at most 10 s). NTP slewing is fine.
* **A frozen process** (container paused, VM suspended) longer than its lease runs its step
  on resume until its renewer notices, at once: a moment of overlap.
* **Redis with replication or failover** (ElastiCache) can lose acknowledged writes on
  failover; this design assumes one local Redis. Revisit before moving Redis.
* **Editing admission keys** by hand (`ada:admission:*`): deleting a kind's hash or changing
  its `server` field only pauses admissions; other edits are found at the holders' next
  renewal, at most 10 s of overlap. Operators must not edit them.
* **Memory.** Admission bounds how many heavy steps run at once, not how much memory each
  one uses (section 8).

## 8. Memory: what is limited, and what is not

Admission (section 7) decides how many heavy steps run at once. How much memory they and the
rest of the stack use is bounded only as far as the limits below reach; the total has not
been measured on the target 4 GiB server, so no claim of complete memory safety is made.

| Where | Limit | Not covered |
|---|---|---|
| Training child | `RLIMIT_DATA` = `ML_MAX_MEMORY_MB` (2,048), plus row, feature, category, matrix-cell and model-size limits | memory that is not data (stacks, mapped files); the parent's copy of the answer (the model, capped at four times `ML_MAX_MODEL_MB` plus 64 MiB) |
| Query child | DuckDB's `memory_limit` = `ANALYSIS_MEMORY_LIMIT_MB` (512) for DuckDB's own buffers, no spilling; optionally `QUERY_MAX_MEMORY_MB` for the whole child (`RLIMIT_DATA` above its starting size; 0 = off, the default) | without the optional limit: the Parquet read (`pyarrow` reads the columns the query needs into memory before DuckDB sees them, up to `DATASET_MAX_ROWS` rows), the result's conversion to Python values; in the parent, the answer (at most 64 MiB) |
| Upload child | `MAX_UPLOAD_SIZE_MB` (50), `DATASET_MAX_ROWS`, `DATASET_MAX_COLUMNS`, XLSX package limits; optionally `UPLOAD_MAX_MEMORY_MB` (0 = off) | without the optional limit: parsing and profiling memory grows with the data but is not capped by the file size (the Arrow table, XLSX shared strings, wide string columns, the profiling sample); in the parent, the spooled upload (on disk) |
| API and worker processes | none of their own | cached models (`ML_MODEL_CACHE_SIZE` × the model's size), model loads under way (at most `ML_MAX_MODEL_LOADS` at once), a child's answer while it is received, request handling |
| PostgreSQL, Redis, MLflow, the proxy | their own settings ([database.md](database.md), Compose) | |

The optional child limits count from each child's size when it starts (it inherits the fork
server's libraries), so the value is what the step itself may allocate. A step over its limit
answers `422 DATASET_LIMIT_EXCEEDED` (upload) or `422 QUERY_RESOURCE_LIMIT` (query), and its
child is gone (tested). They are off by default because a value that fits one server and
dataset mix can refuse valid work on another: set them from measurements on the target
server. The production-like benchmark ([testing.md §6](testing.md#6-memory-and-capacity-benchmark-production-like-stack))
measured the whole stack in the Docker Desktop VM, not on a 4 GiB server.

Calibrating them on the production images (the local smoke, [aws.md](aws.md#7-memory-budget))
found two ways a limit could be reported wrongly, both fixed and tested: a workbook parser
that ran out of memory reported the file as malformed (a `MemoryError` now reaches the
limit), and native code (Arrow, DuckDB) that cannot allocate can abort the child instead of
raising, which answered 500 (a child that dies under a configured limit, `StepDiedError`, is
now that limit's 422; without a limit it stays an internal error). The acceptance
environment starts with `UPLOAD_MAX_MEMORY_MB=1024` and `QUERY_MAX_MEMORY_MB=512`: candidates
with a margin over the local measurements, measured again on the instance.

A child's answer is received into one buffer of its announced size and unpickled from a view
of it, so the parent holds the answer once plus the objects it becomes (tested with a 32 MiB
answer: under 2.2 times its size); each heavy step logs its answer's size
(`isolated_answer_received`). On the production images the largest answer of the benchmark
workloads was about 23 KB (the 50,000 x 50 training): the data stays in storage.
* **Development and tests** may use `ADMISSION_STORE=memory` (slots per process) and inline
  steps (cannot be killed); production refuses both.
* **Other Redis users.** At the time of these drills the rate limiter's counters failed open
  and had no deadline (with the Redis container gone, a request first spent about 4 s in that
  lookup). Since then they wait at most 0.25 s and count in the process while Redis is down
  (section 6); the drills of the production stack ([testing.md](testing.md)) run with that.

**Failure drills on the production-like stack** (its own containers and volumes; disposable
data; `.benchmark-out/failure-tests-final-2.json`), on the final code:

| Drill | Result |
|---|---|
| Redis stopped, then an upload | `503 SERVER_BUSY` (`store_unavailable`) after 5.0 s of admission (10.0 s for the request, see above); after Redis was started again the next upload succeeded |
| Redis stopped 3 s into a 50,000 × 50 training | revoked (`unconfirmed`) 20.0 s after the grant, the child killed with 10.0 s to spare before the lease could run out; `503 SERVER_BUSY`; the API back to its three processes |
| Redis restarted 3 s into a training | the training completed (`201`), no revocation |
| The admission keys and the marker deleted 3 s into a training, an ML job asking for the slot at once | the training revoked (`lost`) at its next renewal, 6.8 s after the loss; the job admitted 31.2 s after the loss (waited 30.6 s), after the training's child had stopped; Redis logged the pause; the job succeeded |
| The API killed (SIGKILL) during a training, an ML job waiting for the slot | the container and every process in it gone (four before, the training child included; three after the start); the job admitted 30.9 s after the dead API got the slot, 27.5 s after the kill, and succeeded. Docker does not restart a container it was told to kill (a crash or an out-of-memory kill would restart it), so the drill started it |

Before the store calls had a deadline, the same drill revoked 21.5 s after the grant
(renewals blocked about 3 s each), which is why they now have one.

**Overload behaviour, exactly.** A request polls for a slot (0.1 s, doubling to 1 s) for at
most `ADMISSION_REQUEST_WAIT_SECONDS` (30), or 5 s once Redis is unreachable, then answers
`503 SERVER_BUSY`, `Retry-After: 10`, details `{"operation", "retry_after_seconds"}`. A job polls
for at most `ADMISSION_JOB_WAIT_SECONDS` (600) and then fails `SERVER_BUSY`. Waiting is not
first come, first served: any waiter may get a freed slot, and a waiter can lose to newcomers
until its wait is over. After Redis starts without the marker (the first deployment, a data
loss), nothing heavy starts for 30 s, so a request in that window may get a 503. A slot
revoked during a step answers `503 SERVER_BUSY` (request) or fails the job `SERVER_BUSY`; a
training step is never retried, because its side effects may already exist.
