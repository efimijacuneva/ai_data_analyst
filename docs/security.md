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
| 5 | **Broken object-level authorization (IDOR)** | All repository reads are scoped by `owner_id`. Foreign resources return `404` (existence is not revealed). Tests cover cross-user access for every resource. *Phase 2: `CurrentUser` dependency and the rule are in place (`/me` is proven per-user); the first owned resources and their cross-user tests arrive in Phase 3* | 2+ |
| 6 | Malicious uploads | Extension allowlist, content sniffing, streamed size limit, parse limits. Excel formulas and macros are never evaluated | 3 |
| 7 | Path traversal via filename | Filenames never used in paths. Object keys come from server UUIDs | 3 |
| 8 | CSV/formula injection on export | Values starting with `= + - @` are escaped when exported to CSV | 10–11 |
| 9 | **SQL injection / LLM-generated SQL** | The LLM never writes executable SQL. It emits a validated DSL plan, our compiler generates the SQL, and values are bound parameters | 4 |
| 10 | Analytics escaping the sandbox | DuckDB in-memory, `enable_external_access=false`, `lock_configuration=true`, memory/thread/time/row limits. App Postgres unreachable | 4 |
| 11 | **Arbitrary code execution** | No `eval`/`exec`, no shell, no pickle from untrusted sources. The LLM can only return data, never code that runs | 4–7 |
| 12 | **Prompt injection** | No side-effecting tools, schema validation of every LLM output, delimited and truncated data in prompts, grounding check on answers, injection cases in the eval set | 5–6, 8 |
| 13 | Resource exhaustion | Upload size limit, query timeout, row caps, Celery time limits, bounded LLM retries and `max_tokens` | 3–9 |
| 14 | Secret leakage | Secrets only via env / SSM. `.env` git-ignored. Log redaction filter. Settings errors never echo input (`hide_input_in_errors`). SQL errors hide bound parameters (`hide_parameters`), and PostgreSQL `DETAIL:` lines (row values) are scrubbed from logged tracebacks. Secret scan before each phase is reported | 0+ |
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
| 2026-09-24 | 2 | Authentication and authorization | Found and fixed: (a) a too-short or malformed secret would have been echoed in the startup validation error, so settings now hide input; (b) a concurrent duplicate registration raised the unique violation at flush, outside the handler, so it returned 500 instead of 409 (fixed, with a regression test); (c) SQLAlchemy/PostgreSQL error text contained row values (email, password hash), so parameters are now hidden and DETAIL lines scrubbed from logs. Verified: no email, password, token or hash in live API logs | ✅ |

## 5. Known limitations (accepted for now)

| Limitation | Why accepted | Planned |
|---|---|---|
| No rate limiting / lockout on login | Needs Redis (arrives Phase 9) for a shared counter | Phase 11 |
| Registration reveals whether an email exists (`409`) | Avoiding it needs an email-verification flow (outbound email) | Documented trade-off; revisit if email is added |
| No refresh tokens or server-side revocation | Short (30 min) access tokens limit exposure; `jti` is included so a denylist can be added | Revisit in Phase 11 |
| HS256 (shared secret) rather than asymmetric keys | One service both issues and verifies tokens | RS256/EdDSA only if other services need to verify |
| Frontend token storage (`sessionStorage`) is XSS-exposed | Bearer tokens keep CSRF out of scope | Phase 10 adds a strict CSP; httpOnly cookies are the hardening path |
