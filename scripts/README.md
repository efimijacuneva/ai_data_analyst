# scripts

Developer scripts. The smoke tests use the Python standard library only and run against the
local stack (`docker compose up -d`). On Windows use `--base-url http://127.0.0.1:<API_PORT>`
rather than `localhost` (Python tries IPv6 first; the ports are published on IPv4 only).

- `generate_sample_data.py`: deterministic (seeded) generator for `sample_data/*.csv`.
  Run: `python scripts/generate_sample_data.py`
- `smoke_analysis_engine.py`: the analytical engine directly: uploads `sales.csv`, runs valid
  plans, shows rejected/malicious plans and cross-user denial.
  Run: `python scripts/smoke_analysis_engine.py --base-url http://127.0.0.1:8000`
- `smoke_agent_workflow.py` (no LLM key; offline demo provider): submits registered example
  questions as **analysis jobs**, waits for the worker, and prints the plan, result,
  VisualizationSpec and ReportData; then an unsupported question, a validator rejection and
  cross-user denial.
  Run: `python scripts/smoke_agent_workflow.py --base-url http://127.0.0.1:8000`
- `smoke_ml_workflow.py` (no LLM key; needs `mlflow`): trains a classifier and a regressor from
  explicit MLPlans on `churn.csv`, prints candidates, the selection rule, test metrics,
  warnings and the MLflow run, predicts (deterministic), submits "predict churn" as an **ml
  job** (the job carries the MLflow run and model), shows rejections (unknown column, a class
  name instead of a model family, a wrong prediction schema, another user's model, an ML
  question in an analysis job) and checks the analysis route.
  Run: `python scripts/smoke_ml_workflow.py --base-url http://127.0.0.1:8000`
- `smoke_jobs.py` (no LLM key): background-job behaviour: back-to-back submissions answered in
  milliseconds, jobs coexisting in the queue, lifecycle timestamps and results, cancelling a
  queued and a running job, cross-user denial.
  Run: `python scripts/smoke_jobs.py --base-url http://127.0.0.1:8000`
- `smoke_llm_workflow.py`: **opt-in** check against a **real** LLM provider (costs provider
  credits; never part of the test suite). The worker uses the provider configured in your
  local `.env`; the script never reads or prints a key. Prints the AnalysisPlan,
  AnalysisResult, VisualizationSpec, grounded narrative and per-call provider/model/token usage;
  exits 1 if validation or grounding fails, 2 if the server still uses the fake provider
  (`--allow-fake` for a dry run with a demo question).
  Run: `python scripts/smoke_llm_workflow.py --base-url http://127.0.0.1:8000 [--question "..."]`
- `job_client.py`: shared helpers for the smoke scripts (submit a job, poll it, read the result).
- `memory_benchmark.py` (no LLM key; fake model only): memory and capacity of the
  production-like stack (`infrastructure/docker/compose.prodlike.yml`: runtime images, the
  small-server settings, two CPUs), separate from the development stack. `up [--enforce]`
  starts it (`--enforce`: per-container limits that add up to the 1.5 GiB budget), `run --out
  .benchmark-out/<name> [--browser]` samples every container's memory once a second from the
  kernel's cgroup counters while running the smoke scripts, the largest allowed uploads (a
  mixed-type spreadsheet at the upload limit included), a 50,000 × 50 training and a
  concurrency test, then reports the P0–P7 criteria (`report.md`), the Docker VM's memory and
  swap activity, PostgreSQL's open connections and, under concurrency, each operation's
  broker-queue wait, admission wait and active time (from the API and worker logs); `stop`
  stops it (volumes are kept). P0 also checks that the measurement is sound (the same
  containers at the end, no sample reading no memory, the connection probe answering,
  admission telemetry for every timed operation, no negative active time); `recheck --out
  .benchmark-out/<run>` applies those checks to a finished run and writes nothing, so earlier
  reports and their verdicts stay as they were. `run --combined` adds the combined maximum
  (the largest upload, two queries, a training, an ML job and model loads at once). Details:
  [docs/testing.md](../docs/testing.md).
- `acceptance.py` (on the acceptance instance only): the A0-A9 run on the production stack,
  `run`, `browser`, `drills`, `record` and `evaluate`, with the thresholds fixed in the script
  ([docs/testing.md](../docs/testing.md#the-a0-a9-harness),
  [docs/runbook.md](../docs/runbook.md#acceptance-run-a0-a9)).
- `aws/` (the owner's, with their own `aws login` session; none touches AWS in CI or the test
  suite; [docs/runbook.md](../docs/runbook.md)): on Windows, `ops.ps1` runs Terraform and the
  `*.sh` scripts in the operator container (`ops-entrypoint.sh`), `release.ps1` builds, scans,
  pushes and smokes a release, `deploy.ps1` runs the deploy document and waits for it, and
  `host.ps1` starts, stops and opens the instance (`common.ps1` holds what they share).
  `init-secrets.sh` creates the environment's secrets in Parameter Store (generated, never
  printed; an existing one is kept; `--dry-run`), `set-llm.sh` stores the language model and its
  key (Groq by default; the key at a prompt that does not echo it; `--off`), `session.sh` opens a Session Manager shell
  or port forward, `restore-drill.sh` downloads the newest backup as the restore operator and
  restores it in a throwaway container on the laptop (writes nothing to AWS; the download stays
  the operator's alone), `leftovers.sh` lists what is still billable after a teardown (read-only; the
  project's CloudWatch alarms count; exit 2, INCOMPLETE, whenever a check could not answer),
  `empty-backup-bucket.sh` empties the backup bucket for its teardown once no version is locked
  any more (the backups and the backup-policy check's objects; any other key stops it; lists only
  without `--delete`; never the governance bypass).
- Test accounts: each smoke run registers one or two new throwaway accounts, and the API allows
  `REGISTER_MAX_PER_IP_PER_HOUR` registrations (10 by default) per client address per hour. A
  refused registration stops the script at once with **exit code 3**, the API's status, error
  code and message, and how long to wait when rate limited.
- Tracing: with `LANGFUSE_ENABLED=true` and the `observability` profile running, every job the
  scripts start appears in the Langfuse UI as an `ai-data-analyst.workflow` trace (the ML trace
  carries the MLflow run id); with Langfuse off or down they behave exactly the same.
- `verify_database_setup.py` (Docker and the backend dev image): the production database
  design ([docs/database.md](../docs/database.md)) in a throwaway PostgreSQL with its data in
  memory: migrations as the schema owner, the application's repositories as the restricted
  role and what it may not do, roles, rights, settings; representative data in every table
  and in MLflow's schema; backups with manifests and checksums, unique names and one backup
  at a time, the restore drill in a second throwaway container and its marker, restores
  compared table by table, backups without checksums or manifest, failed and tampered
  restores, and retention with stale markers and older names. Removes its containers, network and temporary folder at the end; touches nothing
  else.
  Run: `python scripts/verify_database_setup.py`
- `dev.ps1`: Windows helper mirroring the Makefile targets (`make` is not available by default
  on Windows).
