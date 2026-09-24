# Agent System

> **Status:** Design (Phase 0). Implemented in Phase 5 (graph and agents), Phase 6 (LLM
> integration) and Phase 8 (tracing).

## 1. Principle: the LLM plans, code computes

LLMs are good at understanding language and bad at arithmetic, and they cannot be trusted
to run code. The agents therefore split work strictly:

| Work | Done by | Never done by |
|---|---|---|
| Understanding the question, intent classification | LLM (structured output) | n/a |
| Choosing columns, aggregations, filters | LLM proposes a **plan**, code validates it | LLM executing anything |
| Aggregations, filtering, time series | DuckDB, via SQL **compiled by our code** | LLM-written SQL |
| Dataset statistics and profiling | Pandas / DuckDB | LLM |
| Target detection and task type | Deterministic heuristics; LLM only to disambiguate | n/a |
| Model training and evaluation | scikit-learn / XGBoost | LLM |
| Charts | Python (matplotlib), from computed result tables | LLM |
| Final answer wording | LLM, **constrained to computed facts** and grounding-checked | n/a |

A consequence: every agent node can run with the `fake` LLM provider in tests, and the
numbers in an answer can be traced back to a query result.

## 2. Analysis workflow (end to end)

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as FastAPI
    participant PG as PostgreSQL
    participant Q as Redis / Celery
    participant W as Worker (LangGraph)
    participant LLM as LLMProvider
    participant DB as DuckDB
    participant S3 as S3
    participant LF as Langfuse

    U->>API: POST /api/v1/analyses {dataset_id, question}
    API->>PG: check ownership, insert analysis (queued)
    API->>Q: enqueue run_analysis(analysis_id)
    API-->>U: 202 {analysis_id, status: queued}
    Q->>W: deliver task
    W->>PG: status = running
    W->>LF: start trace (analysis_id, user_id)
    W->>PG: load dataset version + profile
    W->>LLM: classify intent + draft plan (structured JSON)
    LLM-->>W: IntentPlan
    W->>W: validate plan against the dataset schema
    W->>S3: fetch Parquet copy of the dataset version
    W->>DB: execute compiled, parameterised SELECT (read-only, time and row limits)
    DB-->>W: result table
    W->>W: build chart from the result (if useful)
    W->>S3: store chart and report artifacts
    W->>LLM: explain computed results (facts only)
    W->>W: grounding check: numbers in the answer must match the results
    W->>PG: persist steps, result, report, then status = completed
    W->>LF: end trace (latency, tokens, cost)
    U->>API: GET /analyses/{id}/status, then /result
    API-->>U: answer, table, chart URLs, steps
```

## 3. Agent graph (LangGraph)

```mermaid
flowchart TD
    start([START]) --> ctx["load_context<br/>(deterministic)<br/>schema, profile, sample"]
    ctx --> orch{"orchestrator<br/>(LLM: intent + plan)"}

    orch -->|descriptive or aggregate question| ana["analysis_agent<br/>plan, validate, compile, DuckDB"]
    orch -->|prediction question| mla["ml_agent<br/>target, task, train, evaluate, MLflow"]
    orch -->|question about the data itself| prof["profiling_agent<br/>answer from profile metadata"]
    orch -->|ambiguous| clar["needs_clarification<br/>explain what is missing"]
    orch -->|impossible or unsafe| refuse["unsupported<br/>explain why"]

    ana -->|plan invalid, retries left| ana
    ana -->|result ready| vizq{chart useful?}
    mla --> vizq
    vizq -->|yes| viz["visualization_agent<br/>deterministic chart spec + render"]
    vizq -->|no| rep
    viz --> rep["report_agent<br/>LLM narrative + grounding check"]
    prof --> rep
    clar --> rep
    refuse --> rep
    rep --> finish([END: persist result])

    ana -.->|retries exhausted| fail([END: failed with error code])
    mla -.->|unrecoverable| fail
```

### Shared state (`AnalysisState`)

A typed state object flows through the graph. Each node reads only what it needs and
returns a partial update:

| Field | Written by | Contents |
|---|---|---|
| `analysis_id`, `user_id`, `question` | entry | identifiers and raw question (untrusted) |
| `dataset_schema`, `profile` | load_context | column names/types, profile summary |
| `intent` | orchestrator | `analysis`, `ml`, `profile`, `clarify`, `unsupported` |
| `analysis_plan` | analysis_agent | validated DSL plan |
| `query_result` | analysis_agent | capped result table + row count + SQL (for audit) |
| `ml_result` | ml_agent | task type, target, metrics per candidate, selected model, MLflow run ids |
| `charts` | visualization_agent | artifact ids + chart specs |
| `report` | report_agent | final answer, key figures, caveats |
| `steps`, `errors`, `attempts` | all | audit trail (persisted to `analysis_steps`) |

## 4. Agent responsibilities

### Orchestrator
- Classifies intent and drafts the high-level plan using **one** structured LLM call.
- Routes to the correct agent. Decides whether ML or a visualization is warranted.
- Owns failure handling: bounded retries with validation feedback, then a clean failure
  with an error code instead of a guessed answer.

### Profiling agent (mostly deterministic)
- Loads the stored profile and exposes a **compact schema summary** to the LLM (column
  names, types, a few distinct values). The full dataset is never sent to the LLM.
- Finds candidate columns for the question (name/value matching) to narrow the LLM's choices.
- Answers "about the data" questions (row counts, missing values, column types) directly
  from the profile.

### Analysis agent
- Gets an `AnalysisPlan` from the LLM: a JSON object in a small allowlisted DSL
  (filters, group-by, time bucket, metrics, order, limit, comparisons).
- **Validates** every column against the schema, and every operator and aggregation against
  its allowlist and against the column types.
- **Compiles** the plan to SQL itself: identifiers come from the schema and are quoted, values
  are bound parameters.
- Executes on DuckDB with read-only, time-limited, row-limited settings.
- On a validation error, sends the error message back to the LLM for a bounded retry.

### ML agent
- Detects the target (explicit mention, or profile heuristics such as a binary column named
  `churn`/`target`/`label`) and the task type. Asks for clarification when unsure.
- Runs the deterministic ML pipeline (see [ml-pipeline.md](ml-pipeline.md)) and logs it to MLflow.

### Visualization agent (deterministic)
- Maps result shape to a chart: time bucket to a line chart, category and metric to a
  bar chart, two metrics to a scatter plot, classification to a confusion matrix and feature importance.
- Renders PNG with matplotlib and stores it in S3 as an artifact.

### Report agent
- Asks the LLM to write the answer **only from the provided result table and metrics**.
- **Grounding check:** numeric values cited in the answer must match values in the computed
  results (after rounding). If the check fails, it retries once, then falls back to a
  deterministic template answer.

## 5. Prompt-injection posture

Dataset content (cell values, column names) and the question are **untrusted**. Mitigations:

1. The LLM has **no tools that can cause side effects**. It only returns structured data
   that our code validates, so an injected instruction can at worst produce an invalid or
   irrelevant plan.
2. Dataset content is placed in clearly delimited data sections of the prompt and truncated.
3. Plans that reference non-existent columns or disallowed operations are rejected by the validator.
4. The evaluation set includes injection cases (see [testing.md](testing.md)).
