# Frontend

The web UI: React + TypeScript + Vite, built in Docker and served by nginx (ADR-014, ADR-029).
No local Node.js install is needed.

**What a user can do:** register, log in and out; upload CSV/XLSX datasets (with progress) and
new versions; browse datasets, versions and column profiles; ask a question as an **analysis**
or **prediction (ML)** job; watch the job's status (it polls until the job finishes); cancel a
queued or running job; read the result (grounded summary, key numbers, the chart described by
the backend's chart spec, the computed table, the validated plan, the executed SQL, workflow
steps and LLM call metadata) or the failure reason; download a finished result as a Markdown
report; browse job history; open trained models (test metrics, confusion matrix, feature
importance) and predict with them.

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

## Markdown report

**Download report (.md)**, above a finished result, saves the result as a Markdown file
(`src/utils/report.ts`, `src/utils/download.ts`). It is built in the browser from the result
already loaded: no request is made, nothing is recomputed, and there is no backend endpoint.

- **Content:** the question, dataset and version, the finish time, the summary with its label,
  key numbers, every computed row (or, for a prediction, the model, metrics, baseline,
  candidates, confusion matrix and feature importance), warnings, and the executed SQL with its
  bound values. Numbers are formatted as on the page (`formatCell`, `formatValue`).
- **Labels:** _Grounded_ only for model text that passed the grounding check; otherwise
  _Fact-only summary_, or a note that there is no summary.
- **Rows:** the analysis result, not the dataset's rows. A top-N result cut off by the plan says
  so; rows beyond the limit were never computed and are not in the file.
- **Bound values** are the plan's constants (values from the question, a LIMIT one row above the
  row limit), the same ones the page shows under the executed SQL; never data rows or
  credentials.
- **Left out:** internal ids (job, dataset, version, model, MLflow run), LLM call records, model
  and prompt names, workflow steps, the raw plan JSON and rejected model answers.
- **Escaping:** text from users, datasets and the model is put on one line and its Markdown and
  HTML characters are backslash-escaped, so it cannot become a heading, list, link, image, HTML
  or a table cell; the SQL sits in a fence longer than any backtick run inside it.
- **File:** UTF-8, named e.g. `analysis-report-sales-2026-10-16.md` or
  `prediction-report-churn-2026-10-16.md`; Cyrillic and other letters in the dataset name are
  kept, characters a filename cannot hold are dropped.

## Security

- **Token:** in memory plus `sessionStorage` (ADR-013), never `localStorage`, a URL or a log.
  A 401 or the token's expiry ends the session; there are no refresh tokens. Each request
  remembers the session it was sent with (a generation that changes at every login and
  logout), so a late 401 for a request sent before the user logged out and in again does not
  end the newer session; neither does a late answer to a restored session's `/auth/me` check.
  A login goes on after each answer only while it is the latest attempt and the user has not
  logged out meanwhile: an earlier attempt that answers last, or a login the user logged out
  of, changes nothing. A session whose `/auth/me` fails right after the login is ended, not
  kept without a user. The login page follows its latest submission and navigates only when
  the login took effect (tested with answers held back and released in every order).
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
job, downloads both Markdown reports and checks their names and content, predicts with the
model, cancels a job, checks the history and logs out, and fails on any page error, console
error or CSP violation. Screenshots and the downloaded reports go to `.e2e-out/` (git-ignored).

## Structure

```text
src/api/          HTTP client, typed endpoints, backend contract types
src/auth/         token store (memory + sessionStorage), auth context
src/components/   layout, tables, feedback, upload, ask form, result views, charts/
src/hooks/        useAsync (page data), useJobPolling
src/pages/        login/register, datasets, dataset detail, job, jobs, models
src/test/         test setup, fetch mock, fixtures
src/utils/        formatting, error messages, the Markdown report and the file download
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
