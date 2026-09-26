# Security

> **Status:** Threat model and planned controls (Phase 0). Each control lists the phase that
> implements it. A full security review is performed in Phase 11 and recorded at the end of
> this document.

## 1. Trust boundaries

| Input | Trust level | Why |
|---|---|---|
| HTTP requests | untrusted | anyone can call the API |
| Uploaded files (bytes, filenames, headers, cell values) | **untrusted** | attacker-controlled content |
| User questions | **untrusted** | may contain prompt injection |
| LLM output | **untrusted** | can be wrong, manipulated by injected content, or malformed |
| Environment configuration and secrets | trusted, sensitive | provided by the operator |

## 2. Threats and controls

| # | Threat | Control | Phase |
|---|---|---|---|
| 1 | Credential theft / weak password storage | ✅ Argon2id (`pwdlib`, argon2-cffi defaults m=64 MiB, t=3, p=4) with transparent rehash on login when parameters change. Passwords 12–128 chars. Plaintext never stored or logged | 2 |
| 2 | Token forgery / misuse | ✅ JWT HS256, secret ≥ 32 chars from env (`SecretStr`). Algorithm pinned in config and at decode (`none`/HS512 rejected). Required and validated claims: `sub`, `exp`, `iat`, `nbf`, `iss`, `aud`, `jti`, `type`. 30-minute expiry. Deleted or disabled users are rejected even with a valid token | 2 |
| 3 | User enumeration | ✅ Login: identical `401 INVALID_CREDENTIALS` body for unknown email and wrong password; timing equalised by verifying a dummy hash; disabled status revealed only after a correct password. *Registration does reveal that an email exists (`409`); see Limitations* | 2 |
| 4 | Brute force | Rate limiting on the login endpoint | 11 |
| 5 | **Broken object-level authorization (IDOR)** | All repository reads are scoped by `owner_id`. Foreign resources return `404` (existence is not revealed). Tests cover cross-user access for every resource. ✅ *Phase 3: every dataset repository read takes `owner_id`; cross-user tests cover list, detail, version detail (including pairing one's own dataset id with another user's version id), delete and add-version, and check the owner's data is unchanged afterwards* | 2+ |
| 6 | Malicious uploads | ✅ Extension allowlist + declared-MIME check + content sniffing (binary signatures, NUL bytes, strict UTF-8; OOXML structure). Size limit enforced in middleware (declared and streamed) and while spooling. XLSX: zip-bomb limits (entries, total size, ratio), macro (`vbaProject.bin`) and encrypted packages rejected, formulas never evaluated (`data_only`), external links not loaded, XML via **defusedxml**. Row/column limits. Parser errors become 422 without echoing content | 3 |
| 7 | Path traversal via filename | ✅ The client filename is display-only (sanitised: last component, control/format characters removed). Temp files have fixed server names. Object keys come from UUIDs and an enum, and **every storage call re-validates its key** (no `..`, `\`, absolute paths or control characters) | 3 |
| 8 | CSV/formula injection on export | Values starting with `= + - @` are escaped when exported to CSV | 10–11 |
| 9 | **SQL injection / LLM-generated SQL** | ✅ No SQL is accepted from anyone: plans are a typed DSL (enums, `extra=forbid`, strict types); the compiler is the only SQL author, with identifiers from the schema via `quote_identifier` and values as named parameters. Golden-SQL tests plus property tests over generated hostile names and values | 4 |
| 10 | Analytics escaping the sandbox | ✅ Fresh in-memory DuckDB per query over a registered Arrow table; `enable_external_access=false`, extensions off, configuration locked, no disk spill; single-SELECT check (parser + prefix); memory, thread, time, row, column and plan-size limits. App Postgres unreachable. Tests attack it with `COPY`, `ATTACH`, `INSTALL`, `LOAD`, file readers, `glob`, the metadata URL, multi-statements, runaway and memory-hungry queries | 4 |
| 11 | **Arbitrary code execution** | No `eval`/`exec`, no shell, no pickle from untrusted sources. The LLM can only return data, never code that runs | 4–7 |
| 12 | **Prompt injection** | ✅ *(architecture, Phase 5)* Planners can only return an `AnalysisPlan`; every other output (e.g. SQL text) is `PLAN_NOT_STRUCTURED`. Tools are owner-bound with no identity/SQL/code inputs. Plans are validated three times (structure round-trip, schema rules, the engine). The planner's context is bounded metadata. ✅ *Phase 6:* model output parsed strictly into closed models with no SQL/code/identity/secret fields; untrusted text only in allowlisted, JSON-encoded, `<>&`-escaped data blocks; versioned system prompts with data-not-instructions rules; routing through an allowlist that fails closed; grounding check on generated prose with a fact-only fallback. Tests inject "ignore previous instructions", SQL, fake system messages, secret requests and chart/code instructions through column names, values, dataset names and the question, and script a "compromised" model | 5–6, 8 |
| 13 | Resource exhaustion | Upload size limit, query timeout, row caps, Celery time limits. ✅ *Phase 6:* per-request `LLM_TIMEOUT_SECONDS`, SDK retries ≤ 3 (transient only), planning attempts ≤ 3, one narrative regeneration, per-task output caps (512 / 4,096 / 2,048 tokens) and a 20,000-character answer limit | 3–9 |
| 14 | Secret leakage | Secrets only via env / SSM. `.env` git-ignored. Log redaction filter. Settings errors never echo input (`hide_input_in_errors`). SQL errors hide bound parameters (`hide_parameters`), and PostgreSQL `DETAIL:` lines (row values) are scrubbed from logged tracebacks. Secret scan before each phase is reported. ✅ *Phase 6:* `LLM_API_KEY` is a `SecretStr` passed only to the SDK client; provider exceptions are replaced by fixed messages (`from None`), so an upstream error echoing the key never reaches logs or clients (tested); prompts, completions and questions are never logged; SDK/HTTP-client loggers pinned to WARNING | 0+ |
| 21 | **LLM output controlling security decisions** | ✅ User, owner, dataset and version ids, storage keys, connections, keys and authorization come from trusted application state only; the model receives no identifiers and none of its output structures can carry one (tested over the model tree). Architecture tests confine provider SDKs to their modules and forbid data, storage, process and filesystem imports in LLM-facing code | 6 |
| 15 | CORS abuse | Explicit origin allowlist from config. No `*` together with credentials | 1 |
| 16 | Information disclosure in errors | Central exception handlers return `{error: {code, message}}`. Stack traces only in logs | 1 |
| 17 | Over-privileged cloud access | IAM roles scoped to a single bucket, repositories and parameters. OIDC for CI. No long-lived keys | 12–14 |
| 18 | Public data exposure | Locally: the emulator requires signed requests (credentials are mandatory in Compose; anonymous access is tested to return 403). API responses never include object keys. AWS: S3 Block Public Access, SSE, IAM role scoped to the bucket, short-lived presigned URLs | 3, 12 |
| 19 | Vulnerable dependencies / images | Pinned lockfile, slim base images, non-root containers, ECR scan on push, dependency audit in CI | 1, 13 |
| 20 | Model deserialization | ✅ *Phase 7:* models are loaded only from our own MLflow store (never uploaded), in **skops** format (no pickle anywhere in the application, enforced by an architecture test), after checking the file's SHA-256 against the owner-scoped `ml_models` row, with an explicit allowlist of trusted types; a crafted artifact referencing `os.system` is refused even with a matching hash (tested) | 7 |
| 22 | **LLM-driven code or resource abuse in ML** | ✅ *Phase 7:* the model only produces an `MLPlan` (enums and column names; no code, class names, imports, hyperparameters or paths, tested over the model tree); `MODEL_REGISTRY` maps enums to classes (no lookup by name); training runs in a separate process killed after `ML_TRAIN_TIMEOUT_SECONDS` with `RLIMIT_DATA` = `ML_MAX_MEMORY_MB`, plus row/feature/candidate/category/matrix/model-size limits; the training process has no network, database or storage access | 7 |
| 24 | **Sensitive data in telemetry** (questions, prompts, completions, rows, predictions, keys sent to a tracing backend) | ✅ *Phase 8:* the tracing interface carries identifiers only (tested over its fields); metadata passes an allowlist of keys with short, character-restricted scalar values; the adapter never sets observation input/output (architecture test) and installs the SDK `mask`; only our own spans are exported, through a private `TracerProvider`; the user is the internal UUID. Tests assert on the exact exported OTLP payload; a live scan of a local Langfuse found no question, prompt, completion, data value or key | 8 |
| 25 | Observability outage as a denial of service | ✅ *Phase 8:* exports run on a background thread with a bounded timeout; every trace call is guarded (first failure → one `observability_error` with the exception type, then the trace is inert); misconfiguration falls back to the no-op tracer; tested against SDK exceptions and a local server that is unreachable, rejects credentials, errors, returns garbage or hangs | 8 |
| 23 | Cross-user model access | ✅ *Phase 7:* every `ml_models` read takes `owner_id` (architecture test over the repository); foreign models and datasets return 404 for read, predict and train (tested); MLflow never decides access; rows are immutable (trigger) | 7 |

## 3. Secrets handling rules

- Real secrets live only in a local `.env` (git-ignored) or in AWS SSM Parameter Store.
- `.env.example` contains placeholders only.
- Tests use generated throwaway secrets and the `fake` LLM provider; provider tests use a
  mocked HTTP transport and an obviously fake key. No test calls a real provider; the real
  provider smoke test (`scripts/smoke_llm_workflow.py`) is opt-in and never sees the key
  (the server reads it from `.env`).
- `LLM_API_KEY` exists only in the local `.env`; `docker-compose.yml` passes it through by
  variable reference and `.env.example` leaves it empty.
- MLflow (Phase 7): the API needs only `MLFLOW_TRACKING_URI`; the S3 emulator keys are given
  to the MLflow server only, and its database password is passed as an environment variable
  (never on the command line). Nothing sent to MLflow contains keys, passwords, tokens,
  prompts, LLM output or dataset rows (tested against the tracking request).
- Langfuse (Phase 8): `LANGFUSE_SECRET_KEY` is a `SecretStr`, given only to the SDK client;
  it and the public key, like every Langfuse profile secret (database, ClickHouse, Redis,
  MinIO passwords, salt, encryption key, NextAuth secret, initial user password), exist only
  in `.env`; `docker-compose.yml` references them without defaults and `.env.example` leaves
  them empty. `langfuse-config-check` names missing variables (never values). Tracing
  errors log the exception type only, so an upstream error echoing a key never reaches the
  logs (tested with a key embedded in the exception message).
- The app refuses to start in `production` if `JWT_SECRET` is missing or too short (Phase 1/2).

## 4. Security review log

| Date | Phase | Scope | Findings | Status |
|---|---|---|---|---|
| 2026-09-24 | 0 | Repository hygiene: `.gitignore` covers `.env`, keys, tfstate and tfvars; `.env.example` has placeholders only; secret scan | No secrets present | ✅ |
| 2026-09-24 | 1 | Config, logging, errors, CORS, containers | DB URL hidden from settings repr; log redaction by key (password/secret/token/api_key/authorization/cookie...); query strings never logged; validation errors do not echo input; 500s return a generic message; readiness logs the exception type only; `X-Request-ID` accepted only if `[A-Za-z0-9._-]{1,64}` (log-injection safe); CORS allowlist, no credentials, wildcard rejected in production; containers non-root; Compose ports bound to 127.0.0.1; secret scan clean | ✅ |
| 2026-09-24 | 2 | Authentication and authorization | Found and fixed: (a) a too-short or malformed secret would have been echoed in the startup validation error, so settings now hide input; (b) a concurrent duplicate registration raised the unique violation at flush, outside the handler, so it returned 500 instead of 409 (fixed, with a regression test); (c) SQLAlchemy/PostgreSQL error text contained row values (email, password hash), so parameters are now hidden and DETAIL lines scrubbed from logs. Verified: no email, password, token or hash in live API logs | ✅ |

## 5. Known limitations (accepted for now)

| Limitation | Why accepted | Planned |
|---|---|---|
| No rate limiting / lockout on login | Needs Redis (arrives Phase 9) for a shared counter | Phase 11 |
| Registration reveals whether an email exists (`409`) | Avoiding it needs an email-verification flow (outbound email) | Documented trade-off; revisit if email is added |
| No refresh tokens or server-side revocation | Short (30 min) access tokens limit exposure; `jti` is included so a denylist can be added | Revisit in Phase 11 |
| HS256 (shared secret) rather than asymmetric keys | One service both issues and verifies tokens | RS256/EdDSA only if other services need to verify |
| Uploaded CSVs must be UTF-8 (Latin-1/Windows-1252 exports are rejected) | Guessing encodings silently corrupts text | Document; revisit with explicit encoding selection if needed |
| Upload parsing and profiling run inside the API request | No worker yet | Moves to Celery in Phase 9 |
| Frontend token storage (`sessionStorage`) is XSS-exposed | Bearer tokens keep CSRF out of scope | Phase 10 adds a strict CSP; httpOnly cookies are the hardening path |
| Prompts and dataset-derived context are sent to the configured LLM provider | Needed for planning; bounded to schema, profile statistics and ≤ 5 short frequent values per column, never rows or identifiers | Choose a provider/data-processing agreement fit for the data; `AGENT_PLANNER=deterministic` sends nothing |
| The grounding check is lexical (English phrase lists, cannot verify number↔category attribution) | Deterministic and testable; failure mode is the fact-only narrative; grounding outcomes are now visible per trace in Langfuse | Langfuse evaluation scores (later) |
| No per-user LLM budget or rate limit | Single-tenant demo scale | Phase 11 (with login rate limiting) |
| Local MLflow server has no authentication | Bound to 127.0.0.1 and the Compose network; host-header allowlist | Phase 12 (auth / private network on AWS) |
| MLflow runs and artifacts are not deleted with their dataset | The app row cascades; MLflow cleanup needs its own job | Phase 11 hardening |
| Training is synchronous inside the API request (separate killable process) | No worker yet | Phase 9 (Celery, same limits) |
| Traces do not contain content, so a trace alone cannot show *what* the model said | Privacy by default; the node, attempt, codes and grounding outcome are usually enough, and the application's own result holds the content | An explicit, access-controlled opt-in only if a real need appears |
| Trace metadata includes the internal user, dataset and workflow UUIDs | Needed for correlation; they are opaque, not personal data | Treat Langfuse access like application-database access |
| The local Langfuse UI has password login (one initial user) and self-signup is not disabled | Bound to 127.0.0.1; local development only | Phase 12 (SSO or private network; `AUTH_DISABLE_SIGNUP`) |

### Phase 3 review (2026-09-25)

| Finding | Fix |
|---|---|
| A workbook with broken XML raised an `xml` `ParseError`, which the open step did not catch, so it would have returned **500** | any failure while opening or reading an untrusted workbook is now a `422` (regression test added) |
| Column headers containing tabs/newlines lost their separators (`First\nName` became `FirstName`) | whitespace is collapsed before control characters are dropped |
| Arrow silently truncated datetimes in `date`/`datetime`-mixed columns (data corruption) | dates are promoted to datetimes first (test added) |
| pydantic-settings reads the environment even in `model_validate`, so test results could depend on the developer's environment | tests clear every settings variable (autouse fixture); this exposed and fixed 6 tests that relied on an ambient `AWS_S3_BUCKET` |
| SeaweedFS runs in allow-all mode if no identity is configured | Compose makes the credentials mandatory; an integration test and the smoke test assert anonymous access is refused |

### Phase 4 review (2026-09-25)

| Finding | Fix |
|---|---|
| DuckDB executes **every** statement in a `;`-separated string | the executor requires exactly one statement (DuckDB's parser) in addition to the compiler never emitting `;` |
| DuckDB's parser reports a rewritten `PRAGMA version` as `SELECT` | the text must also start with `SELECT`/`WITH`; regression test |
| `CREATE TABLE` is permitted in an in-memory sandbox | blocked by the single-SELECT check (test) |
| With a memory cap, DuckDB tried to spill and took ~28 s to fail | `temp_directory=''` disables spilling; fails in ~0.2 s (test) |
| Query errors from DuckDB can quote data | logged by exception type only; clients get a generic `QUERY_EXECUTION_FAILED` |
| `analysis_executed` logs | carry mode, counts, rows and duration only; the live scan found no filter values, dataset values, tokens or passwords |

### Phase 5 review (2026-09-25)

| Finding | Fix |
|---|---|
| `graph.invoke` silently **accepts unknown keys in a dict input** (probed on LangGraph 1.2) | `AnalysisWorkflow.run` always builds a validated `WorkflowState` (`extra="forbid"`); the graph never receives a raw dict |
| Checkpointers **deserialize** state; LangGraph warns that unregistered types will only be blocked in future | `checkpoint_serializer()` builds an explicit allowlist from the state model tree (tested; no "unregistered type" warnings) for Phase 9 persistence |
| `langchain-core` pulls in the LangSmith client (third-party tracing when enabled by env) | `LANGSMITH_TRACING=false` pinned in Compose; no LangSmith keys anywhere |
| A planner could return SQL text or an object built with `model_construct` (skipping validation) | the planner node requires an `AnalysisPlan` instance; the validator re-validates by round trip (tests for both) |
| Tool inputs could let a model choose whose data to read | tools are bound to the authenticated owner at construction; input schemas have no identity fields (tested) |
| Workflow logs | ids, node, status, durations, counts and error codes only; question text, plan values and results are never logged (tested and verified live) |

### Phase 6 review (2026-09-25)

| Finding | Fix |
|---|---|
| Log redaction masks any key containing "token", which would hide LLM usage counts | usage is recorded as `usage{input, output, total}` (Langfuse's shape) instead of weakening the redaction rule; the "no field named like a secret" state test still holds |
| SDK error objects carry the upstream message, request and headers | providers map every SDK exception to a fixed-message `LLMError` raised `from None` (tested with an error body that echoes the key) |
| The `anthropic`, `openai` and `httpx*` loggers log request details at DEBUG | pinned to WARNING in `configure_logging`, whatever `LOG_LEVEL` is (tested) |
| A schema derived for constrained decoding could silently become recursive for mutually recursive models | derivation refuses mutual recursion and recursive fields without an alternative (tests); the strict Pydantic model stays the boundary |
| A truncated answer gave the repair attempt no feedback | truncation now yields an `output_too_long` issue for the repair prompt (test) |
| Workflow and LLM logs (live scan) | contain call metadata only; no question text, prompt, completion, result value or token |

### Phase 7 review (2026-09-26)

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

### Phase 8 review (2026-09-26)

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
