# Agent Orchestration (LangGraph)

> **Status:** Implemented in Phase 5 with a **deterministic planner** (no LLM, no API key).
> Phase 6 replaces the planner with an LLM behind the same `Planner` protocol. Phase 7 adds
> the ML route. Code lives in `backend/app/agents/`.

## 1. Principle: the agent layer decides *what*, deterministic services decide *how*

| Work | Who does it | Never |
|---|---|---|
| Choosing the workflow path | `orchestrator` node (deterministic now, LLM intent classifier in Phase 6) | n/a |
| Turning a question into an analysis | `Planner` → **`AnalysisPlan`** (typed DSL, ADR-007) | SQL, Python or shell text |
| Checking the plan | Pydantic structure + the analysis service's schema-aware rules | trusting planner output |
| Computing the answer | Phase 4 **`AnalysisEngine`** (compiler + sandboxed DuckDB) | graph nodes touching DuckDB, Parquet, storage or the DB |
| Chart choice | deterministic `VisualizationSpec` (allowlisted chart types) | chart code or JavaScript |
| Final facts | deterministic `ReportData` (key metrics + provenance) | invented numbers; prose comes in Phase 6 |

A planner (today a lookup table, tomorrow an LLM) can at worst produce a wrong or rejected
plan. It has no way to run code or reach data except through the typed, owner-bound tools.

## 2. Graph topology

```mermaid
flowchart TD
    start([START]) --> orch[orchestrator<br/>validate request, choose route]
    orch -->|ok| ctx[dataset_context<br/>owner-scoped schema + profile summary]
    ctx -->|ok| plan["analysis_planner<br/>Planner.create_plan → AnalysisPlan<br/>(LLM here in Phase 6)"]
    plan -->|plan| val[analysis_validator<br/>re-validate structure + schema-aware rules]
    val -->|valid| exe[analysis_executor<br/>AnalysisEngine.run, pinned version]
    val -->|"invalid, attempts left<br/>(feedback = issues)"| plan
    exe -->|result| viz[visualization_planner<br/>allowlisted VisualizationSpec]
    viz --> rep[report_preparation<br/>ReportData: key metrics, provenance]
    rep -->|ok| done[complete<br/>status = succeeded]
    done --> finish([END])

    orch -.->|fatal| fail[handle_failure<br/>status from error kind]
    ctx -.->|"not found / foreign dataset"| fail
    plan -.->|"unsupported / not a plan"| fail
    val -.->|"invalid, no attempts left"| fail
    exe -.->|"engine error / limit"| fail
    rep -.->|unexpected| fail
    fail --> finish
```

- **The only path into `analysis_executor` is from `analysis_validator` with a valid plan.**
  This is asserted on the compiled graph in tests. The executor also refuses on its own if it
  is ever called without a valid plan (defence in depth).
- All routing lives in pure functions in `graph.py` (`after_validator` and friends), each
  unit-tested as a routing table.
- **Termination is guaranteed:** the graph is acyclic except for the plan↔validate repair edge.
  That edge is bounded by `AGENT_MAX_PLANNING_ATTEMPTS` (default **1**, i.e. no repair, since a
  deterministic planner cannot improve; maximum 3), and LangGraph's `recursion_limit` (20) is
  a second hard stop.

## 3. State (`state.py`, `models.py`)

One Pydantic `WorkflowState` (`extra="forbid"`), built and validated by `AnalysisWorkflow.run`
**before** the graph sees it. LangGraph itself would accept an unknown key in a raw dict input,
so the workflow never passes one.

| Field | Written by | Contents |
|---|---|---|
| `workflow_id`, `request_id`, `user_id`, `dataset_id`, `dataset_version_id`, `user_question` (≤ 2,000 chars) | entry | identifiers only; no user object, no token |
| `route` | orchestrator | `"analysis"` (Phase 7 adds `"ml"`) |
| `dataset_context` | dataset_context | `DatasetContext`: ids, version number, row/column counts, per column name/type/semantic type/missing %/unique count/min/max, and ≤ 5 frequent values of ≤ 50 chars for categorical columns; id/date/target candidates |
| `planner_name`, `planning_attempts`, `analysis_plan` | analysis_planner | the plan: an `AnalysisPlan`, never text |
| `validation_result` | analysis_validator | `{valid, issues[{path, code, message}], attempt}` |
| `analysis_result` | analysis_executor | the engine's `AnalysisResult` (already capped at 1,000 rows × 50 columns) |
| `visualization_spec`, `report_data` | visualization / report nodes | see sections 6–7 |
| `status`, `current_step`, `fatal_error` | nodes / terminal nodes | control |
| `errors`, `warnings`, `steps` | every node (append-only reducers) | structured errors, messages, `{node, status, duration_ms}` |

**Never in state:** passwords, JWTs, API keys, secrets, raw rows or files. The bounded frequent
values are the only cell-derived metadata; the Phase 6 planner needs them to write filters such
as `region = "North"`. Worst case (500 columns, maximum-length names and values) is under
400 KB, independent of dataset size, and this is tested. No state type even has a field named
like a secret (tested over the whole model tree).

## 4. Node responsibilities

| Node | Responsibility | LLM later? |
|---|---|---|
| `orchestrator` | rejects blank questions (`INVALID_REQUEST`); picks the route | Phase 6: intent classification |
| `dataset_context` | calls the owner-bound context tool; a missing or foreign dataset/version is `not_found` (404) | no |
| `analysis_planner` | builds a `PlanningRequest` (question, context, attempt, previous issues) and calls `Planner.create_plan`; classifies failures: `UNSUPPORTED_REQUEST` and `PLANNING_FAILED` (planning), a structurally invalid plan (validation), a non-`AnalysisPlan` return such as SQL text (`PLAN_NOT_STRUCTURED`) | **Phase 6: the LLM call** |
| `analysis_validator` | re-validates the plan by round trip (catches `model_construct` or mutated plans), then applies `validate_plan` from the analysis service (the same rules as the engine's compiler, no I/O); grants a repair attempt or fails | no |
| `analysis_executor` | calls the execution tool, which wraps `AnalysisEngine.run`, **pinned to the version that was validated**; maps engine errors (`RESULT_TOO_LARGE`, `QUERY_TIMEOUT`, `QUERY_RESOURCE_LIMIT`, `QUERY_EXECUTION_FAILED`, `DATASET_DATA_UNAVAILABLE`, `STORAGE_UNAVAILABLE`) and the engine's own independent validation | no |
| `visualization_planner` | `plan_visualization` → validated spec; a failure is **non-fatal** (the answer stands, recorded as a warning plus a non-fatal error) | Phase 6+: may *suggest* a spec, which must still pass `validate_spec` |
| `report_preparation` | `build_report_data`: facts only | Phase 6: narrative written from these facts |
| `complete` / `handle_failure` | terminal nodes that set a precise status | no |

Every node runs inside one wrapper that records a `StepRecord` and logs safe metadata
(`workflow_id`, `dataset_id`, node, status, duration). It also turns *any* unexpected exception
into `UNEXPECTED_NODE_FAILURE` (internal), so the graph always reaches a terminal node, and no
exception text is kept.

## 5. Planner boundary (`planner.py`): the Phase 6 seam

```python
class Planner(Protocol):
    name: str
    def create_plan(self, request: PlanningRequest) -> AnalysisPlan: ...
```

`PlanningRequest` holds the question, the bounded `DatasetContext`, the attempt number and
the previous attempt's validation issues (`feedback`, for an LLM's repair loop).

**`DeterministicPlanner` (Phase 5 only)** maps a small catalog of registered questions,
normalised for case, whitespace and trailing punctuation only, to plan templates stored as
JSON-like dicts. Those templates are validated exactly as an LLM's JSON will be. It does **not**
understand language: a paraphrase is `UNSUPPORTED_REQUEST`. The demo catalog covers the sample
datasets:

| Question | Dataset |
|---|---|
| total revenue by category · monthly revenue trend · top customers · average order value | sales |
| customers by region | customers |
| churned customers by contract · average monthly charges by plan · tenure vs monthly charges | churn |

Planner selection happens in one place, `build_planner(settings)` (`AGENT_PLANNER`). Phase 6
adds an LLM-backed implementation there; no node, route or tool changes.

## 6. Tools (`tools.py`)

The operations the agent layer may use, with typed inputs and outputs (`AGENT_TOOLS` lists
their JSON schemas for Phase 6 tool calling):

| Tool | Input → output | Backed by |
|---|---|---|
| `get_dataset_context` | `DatasetContextInput{dataset_id, version_id?}` → `DatasetContext` | `DatasetService` (owner-scoped) |
| `execute_analysis_plan` | `AnalysisExecutionInput{dataset_id, version_id, plan: AnalysisPlan}` → `AnalysisResult` | **`AnalysisEngine.run`** |
| `build_visualization_spec` | `VisualizationInput{plan, result}` → `VisualizationSpec` | `plan_visualization` |
| `build_report_data` | `ReportInput{question, context, plan, result, visualization}` → `ReportData` | `build_report_data` |

- **Owner-bound:** tools are constructed per request with the authenticated user's id. No input
  model has a user, owner, SQL, code, path or key field (tested), so a planner cannot choose
  whose data to read or pass SQL.
- **No second data-access layer:** static tests fail if any agent module imports DuckDB,
  pyarrow, boto3, storage, the compiler or executor, the database layer, `os` or `subprocess`,
  or contains SQL-like text or `eval`/`exec`. Only the two wiring modules (`tools.py`,
  `workflow.py`) may name the services, and only `analysis_executor` uses the execution tool.

The dependency chain is visible in the code:
`analysis_executor` → `AnalysisExecutionTool` → `AnalysisEngine.run` → compiler → sandboxed DuckDB.

## 7. VisualizationSpec (`visualization.py`)

`{chart_type, title, x, y[≤5], series, sort{field, direction}, limit, rationale}` with
`chart_type ∈ {table, bar, line, scatter, histogram}`. It is data, not code: there is no field
for scripts, templates or formulas (the schema's property set is tested), and `extra="forbid"`.
Shape rules are checked per chart type, and `validate_spec` checks every referenced field against
the actual result columns and types.

| Result shape | Chart |
|---|---|
| 0 rows | table |
| aggregate, no group keys (key figures) | table |
| aggregate, first group key is a date/timestamp | line (x = time key, y = numeric measures, series = second key), sorted by x |
| aggregate, categorical group key | bar (x = key, y = measures), sorted by the first measure descending unless the plan specified an order |
| rows, ≥ 2 numeric columns | scatter |
| rows, one numeric column, ≥ 10 rows | histogram |
| otherwise | table |

## 8. ReportData (`report.py`)

`{question, dataset, plan, result: {columns, row_count, truncated, row_limit, preview_rows[≤20]},
key_metrics[≤20], visualization, warnings, provenance}`. Provenance holds the workflow and request
ids, the planner, the engine, the exact SQL and parameters, the engine duration and every step
with its timing.

Key metrics are deterministic and each is traceable to a result cell:
- overall aggregates: one metric per aggregation;
- grouped aggregates: the group count, plus the **highest and lowest** value of the first
  numeric measure *with the group they belong to* (for example "Highest sum of revenue = 234,820.04
  for product_category = Electronics");
- row queries: the row count.

There is **no prose**. The Phase 6 report writer turns these facts into narrative, and a grounding
check can require every number it cites to appear here.

## 9. Error handling and final status

| `status` | Cause (`fatal_error.kind`) | HTTP (test endpoint) |
|---|---|---|
| `succeeded` | complete; visualization failures only add a warning | 200 |
| `planning_failed` | `planning`: `UNSUPPORTED_REQUEST`, `PLANNING_FAILED` | 422 |
| `validation_failed` | `validation`: `INVALID_ANALYSIS_PLAN`, `PLAN_NOT_STRUCTURED` (planner, validator or the engine's own check) | 422 |
| `execution_failed` | `execution`: engine limits and failures | 422 (500 for `DATASET_DATA_UNAVAILABLE`, 503 for storage) |
| `failed` | `not_found`, a blank `request`, or `internal` (`UNEXPECTED_NODE_FAILURE`) | 404 / 422 / 500 |

Failure responses use the standard error envelope. For 422s, `details` holds the workflow id,
status, failing node, issues, the plan (if any) and the executed steps. A 404 has no details,
so it reveals nothing about another user's data. A 500 exposes only the workflow id, and never
exception text.

**Retries:** none for transient failures in Phase 5, since there is no provider to retry.
Provider-specific retry and backoff belong to the Phase 6 LLM provider. The only loop is the
bounded plan-repair edge.

## 10. Execution model and persistence

`AnalysisWorkflow.run` invokes the graph compiled **once per process**, with per-request tools
passed through LangGraph's typed runtime context. It runs synchronously in the request, **without
a checkpointer**: state lives for one invocation. Persistent, resumable runs arrive with Celery
and Redis in Phase 9. For that, `checkpoint_serializer()` already exists: it derives an explicit
deserialization allowlist from the `WorkflowState` model tree, so a (tampered) checkpoint cannot
revive arbitrary types. A test runs the graph with `InMemorySaver` and this serializer.

The test endpoint `POST /api/v1/datasets/{id}/workflow` (`{question, version_id?}`) demonstrates
the graph. The product resource (`/api/v1/analyses`, 202 + polling, persisted analyses and
steps) is Phase 9.

## 11. Observability (Phase 5)

Structured logs only (Langfuse is Phase 8): `workflow_node_completed` (workflow id, dataset id,
node, status, duration), `workflow_node_failed` (exception type only) and `workflow_completed`
(status, planner, attempts, node count, error code, duration). **The question text, plan values
and result values are never logged** (tested and verified live). `LANGSMITH_TRACING=false` is
pinned in Compose, because `langchain-core` ships the LangSmith client.

## 12. Deferred to Phase 6 (by design)

- An LLM-backed `Planner` (Anthropic / OpenAI-compatible through the `LLMProvider` abstraction),
  its prompts, structured-output parsing and provider retries/backoff.
- Raising `AGENT_MAX_PLANNING_ATTEMPTS` so the LLM can repair plans from validator feedback.
- LLM intent classification in the orchestrator.
- The LLM-written narrative, with a grounding check against `ReportData.key_metrics`.
- Prompt-injection evaluation cases (the architecture already confines an injected instruction
  to "a wrong or rejected plan").
