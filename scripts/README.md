# scripts

Developer scripts. Each one is added in the phase that needs it:

- `generate_sample_data.py`: deterministic (seeded, stdlib-only) generator for `sample_data/*.csv`. Run: `python scripts/generate_sample_data.py`
- `smoke_analysis_engine.py`: Phase 4 check against a running stack (stdlib only): upload
  `sales.csv`, run valid plans, show rejected/malicious plans and cross-user denial.
  Run: `python scripts/smoke_analysis_engine.py --base-url http://localhost:8000`
- `smoke_agent_workflow.py`: Phase 5/6 check (stdlib only, no LLM key; offline demo provider): runs the LangGraph
  workflow with registered example questions and prints the plan, result, VisualizationSpec and
  ReportData, then shows an unsupported question, a validator rejection and cross-user denial.
  Run: `python scripts/smoke_agent_workflow.py --base-url http://localhost:8000`
- `smoke_llm_workflow.py`: Phase 6 **opt-in** check against a **real** LLM provider (costs
  provider credits; never part of the test suite). The server uses the provider configured in
  your local `.env`; the script never reads or prints a key. Prints the AnalysisPlan,
  AnalysisResult, VisualizationSpec, grounded narrative and per-call provider/model/token usage;
  exits 1 if validation or grounding fails, 2 if the server still uses the fake provider.
  Run: `python scripts/smoke_llm_workflow.py --base-url http://localhost:8000 [--question "..."]`
- `smoke_ml_workflow.py`: Phase 7 check (stdlib only, no LLM key; needs the `mlflow` service):
  trains a classifier and a regressor from explicit MLPlans on `churn.csv`, prints candidates,
  the selection rule, test metrics, warnings and the MLflow run, predicts (deterministic), runs
  the workflow's ML route ("predict churn"), and shows rejections (unknown column, a class name
  instead of a model family, a wrong prediction schema, another user's model). Also checks the
  analysis route still works.
  Run: `python scripts/smoke_ml_workflow.py --base-url http://localhost:8000`
- Tracing (Phase 8): the smoke scripts need no changes. With `LANGFUSE_ENABLED=true` and the
  `observability` profile running, every workflow they start appears in the Langfuse UI as an
  `ai-data-analyst.workflow` trace (the ML trace carries the MLflow run id); with Langfuse off
  or down they behave exactly the same.
- `smoke_test.py`: end-to-end Scenarios A/B/C against a running stack (Phases 9 and 15)
- `dev.ps1`: Windows helper mirroring the Makefile targets, since `make` isn't available by default on Windows (Phase 1)
