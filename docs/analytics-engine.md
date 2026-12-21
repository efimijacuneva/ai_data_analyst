# Analytical Engine

> **Status:** implemented. The engine is deterministic and LLM-free; the agent workflow
> produces `AnalysisPlan`s and calls the same `AnalysisEngine`.

## 1. Why a DSL instead of SQL

The platform must answer questions about user data **without trusting the text that describes
the question**: neither the user's input nor the LLM's output. SQL is far too
powerful to accept from an untrusted source. DuckDB's dialect alone includes file readers
(`read_csv`, `read_parquet`, `glob`), `COPY`, `ATTACH`, `INSTALL`/`LOAD`, `PRAGMA`s and
multi-statement strings. Filtering such SQL with a blocklist fails open: every feature missed is
a hole.

So the boundary is inverted (ADR-007). A plan can only **describe** an analysis using a small
set of typed, enumerated operations, and the engine's own compiler **writes** the SQL:

```mermaid
flowchart LR
    src["Planner<br/>(a user via /query, or the LLM)"] -->|JSON| dsl["AnalysisPlan<br/>Pydantic: shape, enums, sizes"]
    dsl --> comp["Compiler<br/>schema-aware validation<br/>quoted identifiers + $params"]
    schema[("dataset_versions.column_schema<br/>(immutable)")] --> comp
    comp -->|CompiledQuery| exec["Executor<br/>sandboxed in-memory DuckDB"]
    parquet[("Parquet copy<br/>ObjectStorage")] -->|only referenced columns| exec
    exec --> res["AnalysisResult<br/>JSON-safe rows + metadata"]
    comp -. "InvalidPlanError (422)<br/>path + code + message" .-> src
```

An LLM is good at mapping a question to "group by category, sum revenue, sort descending". It
is not trustworthy as an author of executable code. Emitting a DSL plays to the first strength
and removes the second risk. A wrong plan can only produce a wrong-but-safe query or a
validation error, which the planner gets back as a precise, machine-readable list of problems.

## 2. The AnalysisPlan DSL

`app/services/analysis/plan.py`. All models use `extra="forbid"` and strict types. There is no
field that could carry SQL, a function name, an operator string or code.

A plan is either a **row query** (no aggregations) or an **aggregate query** (≥ 1 aggregation,
optionally grouped). Filters are always combined with AND.

| Field | Meaning | Bound |
|---|---|---|
| `select` | columns to return (row queries only; omit for all columns + derived) | ≤ 100 |
| `derived` | named numeric columns: `{name, expression}`. Expression nodes: `column`, `number`, `binary` (`add`, `subtract`, `multiply`, `divide`) | ≤ 10, depth ≤ 4, ≤ 15 nodes |
| `filters` | row filters (see below) | ≤ 20; `in` ≤ 100 values; strings ≤ 1,000 chars |
| `group_by` | `{column, granularity?, alias?}`; granularity `day` `week` `month` `quarter` `year` (date/timestamp only) | ≤ 5 |
| `aggregations` | `{function, column?, alias, percentile?, other_column?, filters?}`; `filters` make it a **conditional aggregation** (only matching rows count); `other_column` only for `correlation` | ≤ 20; ≤ 5 filters each |
| `having` | `{aggregation: <alias>, op, value}` (filters on aggregated values) | ≤ 10 |
| `order_by` | `{field, direction: asc/desc, nulls: first/last}` | ≤ 5 |
| `limit` | explicit top-N (≤ `ANALYSIS_MAX_RESULT_ROWS`) | ≥ 1 |
| `measures` | computed after aggregation from **aggregation aliases only** (below) | ≤ 10 |

**Filters**, discriminated by `op`:

| `op` | Shape | Column types |
|---|---|---|
| `eq`, `ne` | `{column, op, value}` | integer, float, string, date, timestamp, boolean |
| `gt`, `gte`, `lt`, `lte` | `{column, op, value}` | integer, float, string, date, timestamp |
| `in`, `not_in` | `{column, op, values: [...]}` | integer, float, string, date, timestamp, boolean |
| `between` | `{column, op, low, high}` (inclusive; low ≤ high) | integer, float, string, date, timestamp |
| `is_null`, `is_not_null` | `{column, op}` | any |
| `contains`, `starts_with`, `ends_with` | `{column, op, value, case_sensitive=true}` (literal match, `%` and `_` are ordinary characters) | string |

**Aggregations:**

| `function` | Input types | Result |
|---|---|---|
| `count` | any, or no column (counts rows) | integer |
| `count_distinct` | any | integer |
| `sum` | integer, float | same as input |
| `avg`, `stddev` (sample), `median`, `percentile` (`0 < p < 1`, linear interpolation) | integer, float | float |
| `min`, `max` | integer, float, string, date, timestamp | same as input |

Aliases (`alias`, derived `name`) match `^[A-Za-z_][A-Za-z0-9_]{0,63}$`. Output names must be
unique case-insensitively (DuckDB identifiers are case-insensitive even when quoted).
Descriptive statistics are ordinary aggregations: count, mean, stddev, min, max, median and
percentiles, in one plan (the upload-time profile also has them per column).

### Example: "Which product category generated the highest revenue?"

```json
{
  "group_by": [{"column": "product_category"}],
  "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
  "order_by": [{"field": "revenue", "direction": "desc"}],
  "limit": 1
}
```

### Example: monthly revenue trend for 2024, per region, where the month had > 2,000 revenue

```json
{
  "filters": [{"column": "order_date", "op": "between", "low": "2024-01-01", "high": "2024-12-31"}],
  "group_by": [
    {"column": "order_date", "granularity": "month", "alias": "month"},
    {"column": "region"}
  ],
  "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
  "having": [{"aggregation": "revenue", "op": "gt", "value": 2000}]
}
```

### Example: derived column (revenue per unit), top 10 rows

```json
{
  "derived": [{"name": "unit_revenue", "expression": {
      "kind": "binary", "op": "divide",
      "left": {"kind": "column", "column": "revenue"},
      "right": {"kind": "column", "column": "quantity"}}}],
  "select": ["order_id", "product", "unit_revenue"],
  "order_by": [{"field": "unit_revenue", "direction": "desc"}],
  "limit": 10
}
```

### Shares, differences, growth and correlation

Aggregate functions: `count`, `count_distinct`, `sum`, `avg`, `min`, `max`, `stddev`, `median`,
`percentile`, and **`correlation`** (Pearson, over complete pairs of `column` and
`other_column`, both numeric). Every correlation also returns **`<alias>_pairs`**, the number of
complete pairs it used (`regr_count`).

**Measures** turn aggregations into the numbers questions usually ask for. Each reads
aggregation aliases only, so a model can never write the arithmetic itself:

| `kind` | Fields | SQL (inputs cast to DOUBLE) | Unit |
|---|---|---|---|
| `ratio` | `numerator`, `denominator`, `percent` (default false) | `num / NULLIF(den, 0)` (× 100) | `percent` if `percent` |
| `share_of_total` | `of` (a `sum` or `count`; needs `group_by`) | `agg / NULLIF(sum(agg) OVER (), 0) * 100` | `percent` |
| `difference` | `value`, `baseline` | `value - baseline` | — |
| `percent_change` | `value`, `baseline` | `(value - baseline) / NULLIF(abs(baseline), 0) * 100` | `percent` |

```json
{
  "aggregations": [
    {"function": "sum", "column": "revenue", "alias": "revenue_2024",
     "filters": [{"column": "order_date", "op": "between", "low": "2024-01-01", "high": "2024-12-31"}]},
    {"function": "sum", "column": "revenue", "alias": "revenue_2025",
     "filters": [{"column": "order_date", "op": "between", "low": "2025-01-01", "high": "2025-12-31"}]}
  ],
  "measures": [
    {"kind": "percent_change", "alias": "revenue_growth", "value": "revenue_2025", "baseline": "revenue_2024"}
  ]
}
```

compiles to `sum("revenue") FILTER (WHERE "order_date" BETWEEN $p1 AND $p2)` for each period and
the growth expression above; with a `group_by` it gives growth per group. A share of one segment
is a `ratio` of a filtered and an unfiltered aggregate (`percent: true`); shares of every group
are `share_of_total`. Results mark percentage columns with `unit: "percent"`.

Rules (each reported for repair): measures reference aggregation aliases (not columns or group
keys, `unknown_aggregation`); inputs are numeric (`type_mismatch`); `ratio`, `difference` and
`percent_change` take two different aliases; `share_of_total` needs `group_by` and a `sum` or
`count` base (`invalid_measure`); `having` cannot filter a measure
(`unsupported_measure_filter`); measure and pair-count names must not clash with other outputs
(`duplicate_name`); measures can be sorted on. Measures and aggregation filters count toward
`ANALYSIS_MAX_PLAN_OPERATIONS`.

### Rejected plans (examples)

| Plan fragment | Result |
|---|---|
| `{"sql": "DROP TABLE users"}` | 422 `VALIDATION_ERROR` (no such field) |
| `{"op": "like"}` / `{"op": "= 'x' OR 1=1 --"}` | 422 `VALIDATION_ERROR` (operator not in the enum) |
| `{"function": "read_csv"}` | 422 `VALIDATION_ERROR` (function not in the enum) |
| `{"value": "100"}` on a numeric column | 422 `INVALID_ANALYSIS_PLAN` `invalid_value` (no string-to-number coercion) |
| `sum` of a string column; `avg` of a boolean or date | 422 `INVALID_ANALYSIS_PLAN` `type_mismatch` |
| `granularity: "month"` on a text column (even if it holds ISO dates) | 422 `type_mismatch` |
| `{"select": ["revenu"]}` | 422 `unknown_column`, message: *Did you mean: 'revenue'?* |
| 5,000 raw rows with no `limit` | 422 `RESULT_TOO_LARGE` |

Schema-aware errors list **every** problem in one response:
`details: [{"path": "filters[0].value", "code": "invalid_value", "message": "..."}]`. Codes are
stable: `unknown_column`, `type_mismatch`, `invalid_value`, `empty_range`, `duplicate_name`,
`unknown_output`, `unknown_aggregation`, `invalid_measure`, `unsupported_measure_filter`,
`limit_too_large`, `too_many_columns`, `plan_too_complex`.
Messages name columns and fields, **never filter values**.

## 3. Compiler (`compiler.py`): the only place SQL is written

- **Identifiers** come from the version's stored schema (exact, case-sensitive match) or from
  validated aliases. They are always emitted through `quote_identifier` (double quotes, inner
  quotes doubled). A column literally named `x"; DROP TABLE users; --` becomes the identifier
  `"x""; DROP TABLE users; --"`.
- **Values** are always named bound parameters (`$p1`, `$p2`, …), converted strictly per
  column type (dates must be `YYYY-MM-DD`, timestamps ISO 8601, numbers must be JSON numbers,
  booleans must be `true`/`false`).
- **Operators, functions and date parts** come from fixed tables in the compiler, keyed by enum
  members. The only single-quoted literals the compiler ever emits are `'day'`, `'week'`,
  `'month'`, `'quarter'` and `'year'`, and property tests check this over generated plans.
- **Shape:** optional `WITH "base" AS (SELECT *, <derived> FROM "dataset")`, then
  `SELECT … FROM … WHERE … GROUP BY … HAVING … ORDER BY … LIMIT $pN`. Never a `;`, never DDL.
- **Output** is a `CompiledQuery` (SQL, parameters, the dataset columns to load, output names,
  limits). The executor accepts nothing else.
- Aggregate queries without `order_by` are sorted by their group keys, so results are deterministic.

## 4. Execution (`executor.py`, `service.py`)

1. **Resolve the version, owner-scoped:** `DatasetRepository.get_version_owned` or the
   owner-scoped latest version. Another user's dataset is `404`, exactly like a missing one.
2. **Compile** against `dataset_versions.column_schema`. Invalid plans stop here, before any I/O.
3. **Fetch the Parquet copy** through `ObjectStorage` into a temporary directory. The key must
   lie under `datasets/{dataset_id}/versions/{version_id}/` (defence in depth), and a missing
   object is `500 DATASET_DATA_UNAVAILABLE`.
4. **Load only the referenced columns** with `pyarrow.parquet.read_table(columns=...)`. This
   memory is Arrow's, outside DuckDB's `memory_limit`: only `QUERY_MAX_MEMORY_MB` (below)
   bounds it.
5. **Sandboxed DuckDB**, one fresh connection per query:
   - `:memory:` database; the table is **registered as an in-memory Arrow table** named
     `dataset`, so DuckDB never needs file access to see the data.
   - `enable_external_access=false`: every file, network, `COPY`, `ATTACH`, `INSTALL`, `LOAD`
     and `glob` path fails (verified by tests). Extension autoload/autoinstall and
     community/unsigned extensions are off.
   - `memory_limit`, `threads`, and `temp_directory=''` (no spilling to disk: running out of
     memory fails in about 0.2 s instead of thrashing for about 30 s).
   - `SET lock_configuration = true` before the query runs.
   - DuckDB re-parses the SQL and it must be **exactly one `SELECT`** that starts with
     `SELECT`/`WITH` (two checks, because DuckDB reports a rewritten `PRAGMA` as a SELECT).
   - A watchdog thread calls `connection.interrupt()` at the time limit.
   - At most `row_limit + 1` rows are ever fetched.
6. **Convert to JSON-safe values:** `Decimal` becomes int or float (DuckDB `HUGEINT` sums arrive
   as `decimal(38,0)`), NaN/±∞ become `null`, and dates, timestamps and times become ISO 8601.
7. **Clean up:** the connection is closed and the temporary directory removed on every path.

PostgreSQL is never involved in analytics. Only the metadata lookup in step 1 touches it.

### Result

```json
{
  "columns": [{"name": "product_category", "type": "string"}, {"name": "revenue", "type": "float"}],
  "rows": [["Electronics", 234820.04], ["Clothing", 148796.35]],
  "row_count": 2,
  "truncated": false,
  "row_limit": 1000,
  "query": {"sql": "SELECT \"product_category\" AS … LIMIT $p1", "parameters": {"p1": 1001}},
  "execution": {"dataset_id": "…", "version_id": "…", "version_number": 1, "mode": "aggregate", "duration_ms": 4.2}
}
```

`query` holds the exact statement and bound values, for auditability (ADR-007): a report can
show *how* a number was computed. It references only the virtual `dataset` relation; no
database, bucket or object key appears.

## 5. Type and null semantics

| Situation | Behaviour |
|---|---|
| `count` (no column) | counts rows, including rows with nulls |
| `count(column)`, `count_distinct` | ignore nulls |
| `sum`, `avg`, `min`, `max`, `stddev`, `median`, `percentile` | ignore nulls; the result is `null` when there are no non-null inputs (e.g. SUM over zero rows is `null`, COUNT is `0`) |
| Comparisons (`eq`, `ne`, `gt`, …, `in`, `not_in`, `between`, text ops) | a null never matches, so **`ne "North"` excludes rows where the column is null** (SQL three-valued logic). Use `is_null`/`is_not_null` to select nulls |
| Filter value `null` | rejected; use `is_null` |
| Sorting | nulls go **last** in both directions by default; `nulls: "first"` overrides |
| Grouping | nulls form their own group (the engine runs plans as written; for questions, the workflow excludes the missing group from top-N answers: [agents.md](agents.md#4-planning-repair-and-routing)) |
| Division | division by zero yields `null` (`x / NULLIF(y, 0)`); `/` is always floating-point |
| Conditional aggregation over no matching rows | `null` (`count` is `0`); a measure using it is `null` |
| `ratio`, `percent_change`, `share_of_total` with a zero or missing denominator / baseline / total | `null`, never an error; the workflow adds a note naming the cause |
| `percent_change` with a negative baseline | relative to its **absolute** value (from −10 to +5 is +150%); the workflow adds a note |
| `share_of_total` | of the total over the groups in the result **before** `limit` (a top-3 still shows each group's share of all groups); a `having` or a filter (e.g. the workflow's missing-key filter for top-N) narrows that total |
| `correlation` | complete pairs only; `null` when fewer than two pairs or a column does not vary (DuckDB's NaN is reported as `null`); the workflow notes fewer than 10 pairs |
| Non-finite results (e.g. growth from a subnormal baseline overflowing) | `null` (results are JSON) |
| Integer overflow in derived arithmetic | `422 QUERY_EXECUTION_FAILED` |
| Coercion | none: `"5"` is not a number, `1` is not `true`, a text column holding ISO dates is not a date |
| Text dates | only native `date`/`timestamp` columns support date grouping and date comparisons. Ingestion stores ISO dates in CSVs as native `date32` automatically |
| Week buckets | ISO weeks, starting Monday |
| Types without operations (e.g. `duration`) | may be selected, counted and null-checked only |

Without `order_by`, a row query returns rows in stored order (`preserve_insertion_order`),
but callers should not rely on order unless they ask for one.

## 6. Resource limits

All are settings with safe defaults (`app/core/config.py`, overridable via environment):

| Setting | Default | Why this value |
|---|---|---|
| `ANALYSIS_MAX_RESULT_ROWS` | 1,000 | Enough for any chart or table a person reads, and still a small JSON response (~100 KB for 10 columns). Results are for answers, not bulk export. Over the cap **without** an explicit `limit` → `422 RESULT_TOO_LARGE` (never a silent cut). With an explicit `limit` (top-N) → `truncated: true`. The same cap bounds group cardinality |
| `ANALYSIS_MAX_RESULT_COLUMNS` | 50 | Keeps rows readable, and later keeps LLM context small. The dataset may have up to 500 columns: select what you need |
| `ANALYSIS_MAX_PLAN_OPERATIONS` | 50 | Sum of selects, expression nodes, filters, `in` values, group keys, aggregations, having and order terms. Realistic plans use fewer than 15; this bounds compile time and SQL size for machine-generated plans |
| `ANALYSIS_QUERY_TIMEOUT_SECONDS` | 10 | Datasets are ≤ 1M rows / ≤ 50 MB. Every sample-data query takes < 50 ms, so 10 s leaves a 200× margin while bounding a request thread |
| `ANALYSIS_MEMORY_LIMIT_MB` | 512 | ≥ 4× the largest in-memory table an upload can produce. It bounds DuckDB's own buffers only, not the Arrow table read in step 4 or the result's conversion; queries running at once are bounded by the query slots (admission) |
| `QUERY_MAX_MEMORY_MB` | 0 (off) | Optional limit on the whole query child (`RLIMIT_DATA` above its starting size): above it the query answers `422 QUERY_RESOURCE_LIMIT` and the child is gone (tested). Off by default; set from measurements on the target server ([security.md](security.md#8-memory-what-is-limited-and-what-is-not)) |
| `ANALYSIS_THREADS` | 2 | Per-query parallelism; bounds CPU use per request |

The structural limits in section 2 (list sizes, expression depth, string length) are part of
the DSL contract and live in `plan.py`.

## 7. Security boundary summary

| Threat | Control | Tested by |
|---|---|---|
| SQL injection through values | values are only ever bound parameters | compiler golden tests; property tests (arbitrary values); live smoke test (`North' OR '1'='1` matches 0 rows) |
| Identifier injection / hostile column names | exact schema match + `quote_identifier` | tests with `x"; DROP TABLE users; --`, quotes, keywords, `$p1`, Unicode, emoji; Hypothesis-generated names through the real upload normaliser |
| Arbitrary SQL / functions / operators | no SQL field; enums only; fixed SQL tables | structural rejection tests |
| File, network, extension access | `enable_external_access=false`, extensions off, config locked | sandbox tests: `COPY`, `ATTACH`, `INSTALL`, `LOAD`, `read_csv('/etc/passwd')`, `read_text('/proc/self/environ')`, `glob`, metadata-endpoint URL |
| Statement smuggling | single-SELECT check via DuckDB's parser + prefix | `SELECT 1; SELECT 2`, `CREATE TABLE`, `PRAGMA`, `SET` |
| Resource exhaustion | row/column/operation caps, timeout, memory cap without spill, column pruning | limit, timeout (0.3 s) and OOM tests |
| Cross-user access | owner-scoped version lookup (404) | API tests; smoke test |
| Object-key manipulation | keys come from the immutable DB row, must match the version prefix, and are validated by `ObjectStorage` | object-key tests + service check |
| Data leakage via logs/errors | logs carry shape only (mode, counts, rows, duration); errors name fields, never values; DuckDB messages are logged by type only | log assertions in API tests; live log scan |

## 8. HTTP endpoint

`POST /api/v1/datasets/{dataset_id}/query` with body `{"version_id"?: uuid, "plan": AnalysisPlan}`
returns `AnalysisResult`. It exists to exercise the engine directly (tests, the smoke script,
Swagger). The product flow (a natural-language question submitted as a background job,
`POST /api/v1/datasets/{id}/jobs`, see [jobs.md](jobs.md)) calls the same `AnalysisEngine.run`.

## 9. Known limitations

- Filters are AND-only (no OR groups); a derived column can't reference another derived
  column; there is no string manipulation, CASE or windowing. The DSL grows deliberately.
- The Parquet copy is downloaded for every query (no local cache yet). This is fine at ≤ 50 MB;
  a per-version cache in the worker would avoid it.
- Questions run in the Celery worker (jobs); the direct `POST /datasets/{id}/query` endpoint
  runs in the API request thread, bounded by the query timeout.
- `median` and `percentile` use linear interpolation (`quantile_cont`); there is no discrete variant.
- Very large integers in results (> 2^53) are exact in JSON, but lose precision in JavaScript clients.
