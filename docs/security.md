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
| 1 | Credential theft / weak password storage | Argon2id hashing (`pwdlib`). Plaintext is never stored or logged | 2 |
| 2 | Token forgery / misuse | JWT HS256 with a ≥ 256-bit secret from env. `exp`, `iat`, `sub`, `type` claims validated. Short expiry. Algorithm pinned (no `none`) | 2 |
| 3 | User enumeration | Identical `401` for unknown user and wrong password | 2 |
| 4 | Brute force | Rate limiting on the login endpoint | 11 |
| 5 | **Broken object-level authorization (IDOR)** | All repository reads are scoped by `owner_id`. Foreign resources return `404` (existence is not revealed). Tests cover cross-user access for every resource | 2+ |
| 6 | Malicious uploads | Extension allowlist, content sniffing, streamed size limit, parse limits. Excel formulas and macros are never evaluated | 3 |
| 7 | Path traversal via filename | Filenames never used in paths. Object keys come from server UUIDs | 3 |
| 8 | CSV/formula injection on export | Values starting with `= + - @` are escaped when exported to CSV | 10–11 |
| 9 | **SQL injection / LLM-generated SQL** | The LLM never writes executable SQL. It emits a validated DSL plan, our compiler generates the SQL, and values are bound parameters | 4 |
| 10 | Analytics escaping the sandbox | DuckDB in-memory, `enable_external_access=false`, `lock_configuration=true`, memory/thread/time/row limits. App Postgres unreachable | 4 |
| 11 | **Arbitrary code execution** | No `eval`/`exec`, no shell, no pickle from untrusted sources. The LLM can only return data, never code that runs | 4–7 |
| 12 | **Prompt injection** | No side-effecting tools, schema validation of every LLM output, delimited and truncated data in prompts, grounding check on answers, injection cases in the eval set | 5–6, 8 |
| 13 | Resource exhaustion | Upload size limit, query timeout, row caps, Celery time limits, bounded LLM retries and `max_tokens` | 3–9 |
| 14 | Secret leakage | Secrets only via env / SSM. `.env` git-ignored. Log redaction filter. Secret scan before each phase is reported | 0+ |
| 15 | CORS abuse | Explicit origin allowlist from config. No `*` together with credentials | 1 |
| 16 | Information disclosure in errors | Central exception handlers return `{error: {code, message}}`. Stack traces only in logs | 1 |
| 17 | Over-privileged cloud access | IAM roles scoped to a single bucket, repositories and parameters. OIDC for CI. No long-lived keys | 12–14 |
| 18 | Public data exposure | S3 Block Public Access, SSE encryption, access only via API ownership checks and short-lived presigned URLs | 3, 12 |
| 19 | Vulnerable dependencies / images | Pinned lockfile, slim base images, non-root containers, ECR scan on push, dependency audit in CI | 1, 13 |
| 20 | Model deserialization | Models are loaded only from our own MLflow store, never from user uploads | 7 |

## 3. Secrets handling rules

- Real secrets live only in a local `.env` (git-ignored) or in AWS SSM Parameter Store.
- `.env.example` contains placeholders only.
- Tests use generated throwaway secrets and the `fake` LLM provider.
- The app refuses to start in `production` if `JWT_SECRET` is missing or too short (Phase 1/2).

## 4. Security review log

| Date | Phase | Scope | Findings | Status |
|---|---|---|---|---|
| 2026-09-24 | 0 | Repository hygiene: `.gitignore` covers `.env`, keys, tfstate and tfvars; `.env.example` has placeholders only; secret scan | No secrets present | ✅ |
| 2026-09-24 | 1 | Config, logging, errors, CORS, containers | DB URL hidden from settings repr; log redaction by key (password/secret/token/api_key/authorization/cookie...); query strings never logged; validation errors do not echo input; 500s return a generic message; readiness logs the exception type only; `X-Request-ID` accepted only if `[A-Za-z0-9._-]{1,64}` (log-injection safe); CORS allowlist, no credentials, wildcard rejected in production; containers non-root; Compose ports bound to 127.0.0.1; secret scan clean | ✅ |
