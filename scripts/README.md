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
- Test accounts: each smoke run registers one or two new throwaway accounts, and the API allows
  `REGISTER_MAX_PER_IP_PER_HOUR` registrations (10 by default) per client address per hour. A
  refused registration stops the script at once with **exit code 3**, the API's status, error
  code and message, and how long to wait when rate limited.
- Tracing: with `LANGFUSE_ENABLED=true` and the `observability` profile running, every job the
  scripts start appears in the Langfuse UI as an `ai-data-analyst.workflow` trace (the ML trace
  carries the MLflow run id); with Langfuse off or down they behave exactly the same.
- `dev.ps1`: Windows helper mirroring the Makefile targets (`make` is not available by default
  on Windows).
