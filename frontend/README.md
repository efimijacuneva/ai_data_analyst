# Frontend

The web UI: React + TypeScript + Vite, built in Docker and served by nginx (ADR-014, ADR-029).
No local Node.js install is needed.

**What a user can do:** register, log in and out; upload CSV/XLSX datasets (with progress) and
new versions; browse datasets, versions and column profiles; ask a question as an **analysis**
or **prediction (ML)** job; watch the job's status (it polls until the job finishes); cancel a
queued or running job; read the result (grounded summary, key numbers, the chart described by
the backend's chart spec, the computed table, the validated plan, the executed SQL, workflow
steps and LLM call metadata) or the failure reason; browse job history; open trained models
(test metrics, confusion matrix, feature importance) and predict with them.

## How it talks to the backend

- Only through `/api/v1`, on the same origin: nginx proxies `/api` to the `api` service, so no
  CORS is involved. All HTTP goes through `src/api/client.ts` (fetch) and `src/api/endpoints.ts`
  (typed wrappers); uploads use XMLHttpRequest for progress events.
- `src/api/types.ts` mirrors the backend response contracts; no endpoint or field is invented.
- Every error is the backend's `{"error": {code, message, request_id, details}}`; the UI turns
  it into a user-facing message (`src/utils/errors.ts`) and shows the request id as a reference.
  `503 JOB_RESULT_UNAVAILABLE` gets its own message; raw result content, HTML error pages and
  stack traces are never shown.
- Jobs: `POST /datasets/{id}/jobs` once per click (guarded against double submission), then
  `GET /jobs/{id}` every 1.5 s (5 s after 30 s, with backoff on transient errors) until
  `succeeded`, `failed` or `cancelled`; then `GET /jobs/{id}/result`. Cancel uses
  `POST /jobs/{id}/cancel` and reports a running job's cancellation as _requested_ until the
  backend says it is cancelled.

## Security

- **Token:** in memory plus `sessionStorage` (ADR-013), never `localStorage`, a URL or a log.
  A 401 or the token's expiry ends the session; there are no refresh tokens.
- **No executable content from the backend or an LLM:** chart specs are data mapped to a fixed
  set of Recharts components (`src/components/charts/`); unsupported specs degrade to a
  message; all text is rendered as text (no `dangerouslySetInnerHTML`, no `eval`, enforced by
  lint rules).
- **Strict CSP** and security headers from nginx (`nginx/security-headers.conf`): scripts,
  styles and requests from the same origin only, no inline scripts, no framing.
- **No secrets in the bundle:** the app has no configuration at all (no `VITE_*` variables);
  keys stay in the backend and the worker.
- nginx runs as a non-root user (uid 101); only port 8080 in the container, published on
  `127.0.0.1:${FRONTEND_PORT}` (default 5173).

## Commands

```bash
docker compose up -d --build frontend      # build (runs the checks below first) and serve
docker build --target check frontend       # format check, lint, typecheck, unit tests
make frontend-check                        # the same (or .\scripts\dev.ps1 frontend-check)
```

UI: http://127.0.0.1:5173 (`FRONTEND_PORT`). For live development without rebuilding, run
`npm run dev` inside a Node 22 container with `API_PROXY_TARGET` pointing at the API.

**Browser smoke test** (a real Chromium against the running stack; not part of the unit tests):

```bash
docker run --rm --network ai-data-analyst_default \
  -v "$PWD/frontend/e2e:/e2e:ro" -v "$PWD/sample_data:/sample_data:ro" -v "$PWD/.e2e-out:/out" \
  mcr.microsoft.com/playwright:v1.63.0-noble \
  sh -c "cd /tmp && npm i -s playwright@1.63.0 && node /e2e/smoke.mjs"
```

It registers a throwaway user, uploads the sample datasets, runs an analysis and a prediction
job, predicts with the model, cancels a job, checks the history and logs out, and fails on any
page error, console error or CSP violation. Screenshots go to `.e2e-out/` (git-ignored).

## Structure

```text
src/api/          HTTP client, typed endpoints, backend contract types
src/auth/         token store (memory + sessionStorage), auth context
src/components/   layout, tables, feedback, upload, ask form, result views, charts/
src/hooks/        useAsync (page data), useJobPolling
src/pages/        login/register, datasets, dataset detail, job, jobs, models
src/test/         test setup, fetch mock, fixtures
nginx/            server config template and security headers
e2e/              browser smoke test
```

## Known limitations

- The job list API does not return the question text (the jobs table stores no content by
  design), so job history shows the dataset, type, status and times; the question appears on
  the job's result page (from the stored outcome).
- Charts are rendered from the backend's six chart types; anything else is shown as a message.
  Histograms are binned in the browser for display only.
- Explicit-plan model training (`POST /datasets/{id}/models`) has no UI; models are trained by
  prediction jobs.
- No token refresh: after `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` the user logs in again.
