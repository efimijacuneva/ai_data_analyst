# Background jobs (Redis + Celery)

Natural-language questions are answered asynchronously. The API accepts a question as a
**job**, stores it durably in PostgreSQL, queues it in Redis and returns `202` within
milliseconds. A **Celery worker** runs the existing LangGraph workflow (analysis or ML route)
and records the outcome. The client polls the job and then reads its result.

Code: `backend/app/services/jobs.py` (submission, reads, cancellation, reconciliation),
`backend/app/workers/` (Celery configuration, tasks, runner, worker process),
`backend/app/api/routes/jobs.py` (HTTP), `backend/app/db/models/job.py` and
`backend/app/db/repositories/jobs.py` (state machine). Decision record:
[ADR-028](decisions.md#adr-028-background-jobs-durable-state-in-postgresql-celery-only-executes).

## 1. Why asynchronous execution

A workflow calls an LLM several times (routing, planning with repair, the narrative), runs
DuckDB queries and, for ML questions, trains and evaluates models in a separate process.
With a real provider a single request can take tens of seconds; the worst case allowed by the
LLM limits is several minutes. Running that inside an HTTP request holds an API thread and a
client connection for the whole time, breaks on client or proxy timeouts, and loses the work
if the API restarts. As a job, the request returns at once, the work survives disconnects,
and throughput scales by adding workers instead of API threads.

## 2. Architecture

```mermaid
flowchart LR
    client([Client]) -->|"POST /datasets/{id}/jobs"| api[FastAPI]
    api -->|"1. job row (queued)"| pg[(PostgreSQL<br/>jobs)]
    api -->|"2. question"| s3[(Object storage<br/>request.json)]
    api -->|"3. task: job id only"| redis[(Redis<br/>queues analysis, ml)]
    redis --> worker[Celery worker<br/>JobRunner]
    worker -->|"claim / state changes"| pg
    worker -->|"read question,<br/>write result.json"| s3
    worker --> wf[Existing LangGraph workflow]
    wf --> engine[AnalysisEngine / DuckDB]
    wf --> ml[MLService / scikit-learn]
    ml --> mlflow[(MLflow)]
    wf -. "trace (metadata only)" .-> langfuse[(Langfuse)]
    client -->|"GET /jobs/{id}, /result"| api
```

| Component | Responsibility | Holds |
|---|---|---|
| FastAPI | authenticate, validate dataset/version/job type, create the job, publish, serve status and results | nothing long-running |
| PostgreSQL `jobs` | the **source of truth**: lifecycle state, timestamps, retry count, error code, references | identifiers and safe metadata only |
| Object storage | the job's question (`request.json`) and its outcome (`result.json`), under the dataset's prefix | content |
| Redis | the broker: one message per job (the job id); two queues, `analysis` and `ml` | job ids |
| Celery worker | receives the id, runs `JobRunner`, schedules bounded retries | nothing durable |
| `JobRunner` | claims the job, runs the **existing** `AnalysisWorkflow` with owner-bound tools, records the outcome | no business logic |

Celery is only the execution mechanism. It has no result backend, no business logic, and never
decides what a job is: the worker loads everything from PostgreSQL and object storage.

## 3. Job lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> queued: POST /datasets/{id}/jobs
    queued --> running: a worker claims it (exactly one)
    queued --> cancelled: cancel while queued
    queued --> failed: never started (queue timeout, lost input)
    running --> succeeded: result stored
    running --> failed: permanent error, retries exhausted, time limit, lost worker
    running --> cancelled: cancellation observed between steps
    running --> queued: transient failure, bounded retry
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

* Every transition is one conditional `UPDATE ... WHERE id = ? AND status IN (...)`
  (`JobRepository`). The allowed pairs are a table in code (`TRANSITIONS`) and are enforced
  again by a database trigger (`jobs_guard`, migration 0005), which also makes owner, job type,
  dataset, version, workflow id and creation time immutable, and finished jobs read-only.
* Check constraints keep rows coherent: terminal ⇔ `completed_at` set; running ⇒ `started_at`;
  succeeded ⇒ a result reference; failed ⇒ an error code.
* `queued → failed` exists so that a job that can never start ends visibly;
  `running → queued` is the retry path.

**Stored per job:** `id`, `owner_id`, `job_type` (`analysis`/`ml`), `dataset_id`,
`dataset_version_id` (pinned at submission: the latest if none was given), `status`,
`workflow_id`, `request_id`, `celery_task_id`, `worker_hostname`, `retry_count`,
`cancellation_requested`, `error_code`, `error_message_safe`, `result_reference`, `model_id` and
`mlflow_run_id` (ML jobs), `created_at`, `enqueued_at`, `started_at`, `completed_at`,
`updated_at`. **Never stored:** the question, prompts, completions, plans, results, rows,
credentials. The question and the outcome live in object storage; deleting the dataset deletes
its jobs (foreign key cascade) and their documents (same prefix).

## 4. Task payloads

A message carries exactly one argument, the job id as a string (`task_arguments(job_id)`),
with JSON serialisation (pickle is not accepted by any consumer). Tests read the raw message
from an in-memory broker and assert the body is `[["<job id>"], {}, ...]` and under 512 bytes.
User input never names a task: the request's `job_type` is a closed enum (`analysis`, `ml`),
mapped by a fixed table to `jobs.run_analysis` / `jobs.run_ml`; the worker registers exactly
these two tasks and Celery rejects any other name.

## 5. Execution in the worker

`jobs.run_*` → `execute()` (parse the id, call the runner, turn its decision into a retry) →
`JobRunner.run(job_id, job_type, attempt, task_id, worker)`:

1. load the job; skip it if missing, of another type, or not `queued` (duplicate delivery);
2. **claim** it (`queued → running`, `started_at`, task id, worker hostname, retry count);
3. read the question from object storage;
4. run `AnalysisWorkflow.run(...)` with the job's `workflow_id`, owner, dataset and pinned
   version, tools bound to the job's owner, and two hooks:
   * the job type's **allowed route** (`analysis` → analysis only, `ml` → ML only): the router
     still classifies the question; a mismatch fails with `JOB_TYPE_MISMATCH` before any data
     is read, so an analysis job can never start training;
   * a **stop check** before every node: cancellation requested or soft time limit reached;
5. store the outcome document and record the final state (or schedule a retry).

The graph is not rewritten: the hooks are two fields of `WorkflowContext`, read by the existing
node wrapper and orchestrator. Analysis and ML logic stay in `AnalysisEngine` and `MLService`.

## 6. Idempotency and duplicate delivery

Celery with `acks_late` delivers **at least once**: a message can arrive twice (worker crash
before the ack, a republished message, a visibility timeout). Protection is in the database,
not in assumptions about the broker:

* Only one caller can win `claim` (row lock + `WHERE status = 'queued'`); every other delivery
  sees `running`/`succeeded`/`failed`/`cancelled` and exits (`job_skipped`). Tested with eight
  threads claiming at once and four concurrent deliveries of one ML job (one MLflow run, one
  model); verified live by publishing duplicate messages for a finished job.
* `ml_models.workflow_id` has a partial unique index: even a bug elsewhere cannot register two
  models for one workflow run.
* The workflow id never changes: retries and redeliveries run the same logical workflow.

## 7. Retries

| Failure | Retried? | How |
|---|---|---|
| Database unreachable before the claim | yes | Celery retry of the message (job still queued) |
| Object storage unreachable reading the question | yes | `running → queued`, Celery retry |
| `LLM_UNAVAILABLE`, `LLM_RATE_LIMITED`, `LLM_TIMEOUT`, `LLM_USAGE_UNAVAILABLE` (the usage counter was unreachable) | yes, unless the attempt reached ML training | `running → queued`, Celery retry |
| Everything else: invalid plan, unsupported question, validation, not found, provider authentication, malformed output, engine limits, `JOB_TYPE_MISMATCH`, `LLM_USAGE_LIMIT_EXCEEDED`, unexpected errors | **no** | job `failed` at once |

* At most `CELERY_TASK_MAX_RETRIES` (default 2) retries per **job**, backoff 10 s, 20 s, 40 s …
  capped at 5 min. The persisted `retry_count` is the authority: a claim stores the larger of the
  job's count and the message's own counter, and the runner decides with it, so a republished
  message (whose Celery counter restarts at 0) can never restart the budget (tested).
* Bounded total work: provider SDK retries (`LLM_MAX_RETRIES`) happen inside one call, graph
  repairs are bounded by `AGENT_MAX_PLANNING_ATTEMPTS`; a job retry repeats the whole workflow
  at most `CELERY_TASK_MAX_RETRIES` times. Nothing retries unboundedly or recursively.
* An attempt that reached `ml_trainer` is never repeated, so a retry can never create a second
  MLflow run or model.

## 8. Cancellation

`POST /api/v1/jobs/{id}/cancel`:

* **queued** → `cancelled` at once (`200`); a later delivery of its message finds it cancelled
  and does nothing.
* **running** → `cancellation_requested = true` (`202`). The worker checks it **before every
  workflow node** and stops at the next boundary: the remaining node bodies are skipped, the
  graph ends through `handle_failure`, and the job becomes `cancelled`. Work already in
  progress finishes first: an LLM call (bounded by its timeout), a query (bounded by the query
  timeout) or a training run (bounded by `ML_TRAIN_TIMEOUT_SECONDS`). Arbitrary Python code is
  never interrupted mid-operation.
* A cancellation that arrives while the result is being recorded is not lost: the final
  update is one statement that writes `cancelled` instead of `succeeded` if the flag is set, and
  the stored result is deleted. A cancelled job never reports success.
* If ML training completed before the cancellation was observed, the trained model and its
  MLflow run remain and are referenced by the job (`model_id`, `mlflow_run_id`).
* **succeeded / failed** → `409 JOB_NOT_CANCELLABLE`; cancelling a cancelled job returns it
  unchanged.

## 9. Time limits

The worker uses Celery's **threads** pool, because ML training must start its own killable
child process, which a daemonic prefork child cannot do (verified). Celery's own time limits
only work with the prefork pool, so the limits are enforced by the job layer:

| Limit | Default | Enforcement |
|---|---|---|
| Soft: `CELERY_TASK_SOFT_TIME_LIMIT` | 1200 s | checked before every node; the job stops as `JOB_TIMED_OUT` (with its failure details) |
| Hard: `CELERY_TASK_TIME_LIMIT` | 1500 s | reconciliation fails a job still `running` 60 s past it (`JOB_TIMED_OUT`); a late result from that attempt is discarded |

What the hard limit does and does not do: the worker thread cannot be killed, so a truly
stuck attempt keeps running until its current step's own limit ends it. Its state stays safe:
the job is already `failed`, nothing can claim it again (only `queued` jobs are claimable), and
the attempt's final write matches no row, so its result document is deleted and never
published. A side effect the attempt completes in the meantime is not undone: an ML attempt
that finishes training late leaves its MLflow run and model row (owned by the same user), which
the failed job does not reference.

A job's query or training step first takes an **admission slot** (shared with the API's
uploads, queries and trainings: [security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)).
A job waits for one at most `ADMISSION_JOB_WAIT_SECONDS` (600 s; with the training timeout it
must stay below the soft limit, which settings validation enforces), also while Redis cannot
be reached, checking before its first attempt, every 2 s and right after it got a slot whether
it was cancelled or reached its deadline: a cancelled job stops waiting (any slot it got is
returned) and ends `cancelled`; one that gets no slot in time fails as `SERVER_BUSY` (not
retried: it already waited). The time spent waiting counts towards the job's limits.

The step itself runs in a child process. While it runs, the job's cancellation and deadline
are checked every 2 s, and the child is killed at once when either applies (the job ends
`cancelled` or `JOB_TIMED_OUT`), or when the slot is lost; a lost slot fails the job as
`SERVER_BUSY`, and a training step is never retried (its side effects may already exist).

Every step inside a job is bounded on its own as before: DuckDB query timeout, result/row
limits, ML training timeout (the training process is killed) and memory limit, model size, LLM
timeout and retries. The job limits are an extra layer, not a replacement.

## 10. Failure recovery (reconciliation)

`JobReconciler` applies three rules, all plain PostgreSQL queries:

| Situation | Rule | Result |
|---|---|---|
| Committed but never published (broker down, API crashed after the commit, a retry message lost) | queued, `enqueued_at` unset, unchanged for 30 s | published again |
| Never started (message lost, no worker for too long) | queued, unchanged for `JOB_QUEUE_TIMEOUT_SECONDS` (1 h) | `failed` `JOB_QUEUE_TIMEOUT` |
| Worker died, job past its hard limit | running since longer than the hard limit + 60 s | `failed` `JOB_TIMED_OUT` |
| Worker restarted | running on this worker's hostname | `failed` `JOB_WORKER_LOST` |

It runs when a worker starts (`worker_ready`, including the lost-worker rule), after every job a
worker finishes, whenever the API reads a job (`GET /jobs/{id}`, `GET /jobs`), and on demand
(`python -m app.workers.reconcile`). No scheduler process is needed. So a job never stays
`queued` or `running` silently: at the latest, the first status poll after a deadline records
what happened.

Other failures:

* **Enqueue fails at submission:** the API commits the job, responds `202`, and publishes right
  after the response (a background task). A broken broker never delays or fails the request;
  the job stays queued and is published by reconciliation (verified live: Redis stopped →
  `202` in 0.14 s → Redis started → the job ran).
* **Worker crash / kill:** the message is not acked (`acks_late`); on restart the worker fails
  the jobs its previous process was running (`JOB_WORKER_LOST`, verified live with `SIGKILL`);
  the redelivered message then finds the job finished and exits.
* **Database unavailable:** before the claim, the message is retried; after it, a state write
  that fails leaves the job `running` and reconciliation fails it at the hard limit.
* **Dataset deleted during a job:** the job row cascades away; the worker's final update
  matches nothing and its result document is removed.
* **Langfuse unavailable or failing:** tracing is guarded and exported in the background
  ([observability.md](observability.md#2-langfuse)); the job's outcome is unaffected (tested).
* **MLflow unavailable:** the ML route fails with `ML_TRACKING_UNAVAILABLE` (not retried, see
  §7); analysis jobs are unaffected.

## 11. Correlation

```text
request_id (X-Request-ID of the submission)
  └─ job_id ─────────── celery_task_id (every log line of the job carries job_id)
       └─ workflow_id ── Langfuse trace id = f(workflow_id); trace metadata has job_id
            └─ ml jobs:  MLflow run tag ada.workflow_id; the job stores mlflow_run_id, model_id
```

The workflow id is generated once, at submission, and reused by every attempt: one logical
Langfuse trace per job (a retried attempt adds a second root span to the same trace), and the
MLflow run is found from the job and vice versa.

## 12. API

| Method | Path | Result |
|---|---|---|
| POST | `/api/v1/datasets/{dataset_id}/jobs` | `202` job (`status: queued`), `Location: /api/v1/jobs/{id}` |
| GET | `/api/v1/jobs` | own jobs, newest first; `status`, `dataset_id`, `limit`, `offset` |
| GET | `/api/v1/jobs/{job_id}` | job status |
| POST | `/api/v1/jobs/{job_id}/cancel` | `200` cancelled, `202` cancellation requested, `409` finished |
| GET | `/api/v1/jobs/{job_id}/result` | `200 {job, outcome}` when finished; `409 JOB_NOT_FINISHED` before |

```bash
curl -X POST "$API/api/v1/datasets/$DATASET_ID/jobs" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"job_type": "analysis", "question": "total revenue by category"}'
# -> 202 {"id": "...", "status": "queued", "workflow_id": "...", ...}
curl "$API/api/v1/jobs/$JOB_ID" -H "Authorization: Bearer $TOKEN"          # poll
curl "$API/api/v1/jobs/$JOB_ID/result" -H "Authorization: Bearer $TOKEN"   # when finished
```

`outcome.result` holds what the synchronous endpoint used to return (plan, validation, engine
result, ML plan and result, chart specs, grounded report, steps, LLM call metadata);
`outcome.failure` holds the failure code, message, node, issues, plans, steps and LLM calls
(internal and not-found failures carry no details). `outcome` is `null` when the workflow never
ran. A stored result that is missing, not JSON or no longer matches the schema is reported as
`503 JOB_RESULT_UNAVAILABLE` (never echoed). Result keys come only from the job row, built from
server-generated UUIDs and validated by the storage layer. Every job endpoint is owner-scoped:
another user's job is a `404`. Full reference:
[api.md](api.md#6-background-jobs).

Submission is limited per user: a request budget (`JOB_SUBMIT_MAX_PER_USER_PER_MINUTE`),
at most `JOB_MAX_ACTIVE_PER_USER` queued or running jobs (`429 TOO_MANY_ACTIVE_JOBS`), and,
with a real provider, the daily language-model limit (`429 LLM_USAGE_LIMIT_EXCEEDED`, before
anything is stored or queued). The worker charges every real-provider call to the job's owner
before making it ([security.md](security.md#6-rate-limits-and-quotas)).

## 13. Local development

`docker compose up -d` starts `redis` (no published port, append-only persistence) and
`worker` (same image, code and settings as the API, non-root user, healthy when it answers a
control ping). The worker does not autoreload: after changing backend code run
`docker compose restart worker`. Logs: `docker compose logs -f worker` (JSON, same redaction as
the API: `job_started`, `job_finished`, `job_retry_scheduled`, `job_skipped`, ...).

| Setting | Default | Meaning |
|---|---|---|
| `CELERY_BROKER_URL` | Compose: `redis://redis:6379/0` | broker; unset = submission answers 503 |
| `CELERY_WORKER_CONCURRENCY` | 2 | jobs one worker process runs at a time |
| `CELERY_TASK_SOFT_TIME_LIMIT` / `CELERY_TASK_TIME_LIMIT` | 1200 / 1500 s | see §9 |
| `CELERY_TASK_MAX_RETRIES` | 2 | see §7 |
| `JOB_QUEUE_TIMEOUT_SECONDS` | 3600 | see §10 |

Smoke tests (standard library only): `python scripts/smoke_jobs.py --base-url http://127.0.0.1:8000`
submits several jobs, shows them coexisting in the queue, waits for them, cancels a queued and
a running job and checks cross-user denial. On Windows prefer `127.0.0.1` over `localhost`
(Python tries IPv6 first and waits for it to fail; the ports are published on IPv4 only).

Scaling: run more workers (`docker compose up -d --scale worker=3`) or dedicate workers to a
queue (`--queues ml`). Limits and retries are per job, whatever the number of workers.

## 14. Verification

Against the local stack (API, worker with concurrency 2, Redis, PostgreSQL, SeaweedFS, MLflow;
offline demo LLM):

| Check | Result |
|---|---|
| `smoke_jobs.py` | 5 jobs submitted back to back in ≤ 29 ms each; 3 queued while 2 ran; all succeeded with ordered timestamps and results; a queued job cancelled at once (never ran); a running ML job cancelled (`202`) ended `cancelled`; another user got `404` |
| `smoke_agent_workflow.py`, `smoke_ml_workflow.py`, `smoke_llm_workflow.py --allow-fake` | all checks passed through the worker (ML training in its isolated process; the job carries the MLflow run and model) |
| Duplicate delivery | two extra messages for a finished ML job: both `job_skipped already_succeeded`; job unchanged; still one model |
| Worker killed (`SIGKILL`) during an ML job | on restart the worker marked it `failed JOB_WORKER_LOST`; never left `running` |
| Redis stopped during submission | `202 queued` in 0.14 s; after Redis restarted, the next poll published the job and it succeeded |
| Runtime image as a worker | starts as uid 10001 on the threads pool with both queues; degrades gracefully without a database |

Found during these checks and fixed: the `ml` queue bound to the `analysis` exchange (messages
would have reached both queues); Celery's CLI hiding application logs; training processes
unable to import the application under the Celery CLI (`PYTHONPATH`); publishing inside the
request blocking for ~16 s with the broker down.

