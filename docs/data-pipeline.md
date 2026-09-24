# Data Pipeline

> **Status:** Design (Phase 0). Upload and profiling are implemented in Phase 3, analytical
> execution in Phase 4.

## 1. Upload flow

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as FastAPI
    participant V as Validation
    participant S3 as S3
    participant PG as PostgreSQL
    participant P as Profiling

    U->>API: POST /api/v1/datasets/upload (multipart, JWT)
    API->>V: check extension (.csv, .xlsx), declared MIME, size limit (streamed)
    V->>V: sniff content (xlsx must be a zip with the OOXML signature, csv must decode as UTF-8)
    V->>V: parse with pandas (limits on rows and columns), reject empty or malformed
    alt invalid
        API-->>U: 400/413/415/422 {error: {code, message}}
    end
    API->>S3: put original bytes under datasets/{dataset_id}/versions/{version_id}/original/
    API->>S3: put normalised Parquet under .../versions/{version_id}/data.parquet
    API->>PG: insert dataset + dataset_version (sha256, sizes, keys)
    API->>P: profile (inline for small files, Celery task from Phase 9)
    P->>PG: store profile_json, row and column counts, profiling_status
    API-->>U: 201 {dataset, version, profiling_status}
```

### Validation rules

| Check | Rule | Error |
|---|---|---|
| Extension | `.csv` or `.xlsx` only (case-insensitive) | `415 UNSUPPORTED_FILE_TYPE` |
| MIME type | declared type must be plausible; content is sniffed since headers can lie | `415 UNSUPPORTED_FILE_TYPE` |
| Size | `MAX_UPLOAD_SIZE_MB`, enforced while streaming, not after | `413 FILE_TOO_LARGE` |
| Filename | never used as a path. Object keys are UUID-based; the name is sanitised for display only | n/a |
| Parse | pandas parse must succeed; encoding UTF-8 (BOM tolerated) | `422 MALFORMED_DATASET` |
| Empty | at least 1 data row and 1 column | `422 EMPTY_DATASET` |
| Shape | column count and name length limits; duplicate or blank headers made unique | `422 MALFORMED_DATASET` |
| Excel | first sheet only; macros are never evaluated (`openpyxl` does not execute them) | n/a |

## 2. Storage layout (S3)

```text
s3://{bucket}/
├── datasets/{dataset_id}/versions/{version_id}/
│   ├── original/{uuid}.{csv|xlsx}     # exact bytes uploaded (audit, reproducibility)
│   └── data.parquet                   # normalised, typed copy used by DuckDB/ML
├── artifacts/{analysis_id}/           # result tables (parquet/csv), intermediate outputs
├── visualizations/{analysis_id}/      # chart PNGs
├── reports/{analysis_id}/             # rendered report (markdown/JSON)
└── models/{model_id}/                 # exported model artifacts (MLflow also keeps its own copy)
```

- PostgreSQL stores **object keys**, not bytes.
- Keys are built only from server-generated UUIDs, which rules out path traversal.
- The bucket is private. Downloads go through the API (ownership check), which returns
  short-lived presigned URLs or streams the object.

### Why a Parquet copy?

CSV has no types and is slow to scan repeatedly. Converting once at upload time gives
typed columns, compression, and fast columnar reads for DuckDB and pandas, and later
analyses never have to re-parse the CSV. The original file is kept unchanged for auditability.

### Local vs AWS

The same `ObjectStorage` code (boto3) is used everywhere. Locally, `S3_ENDPOINT_URL` points
to an S3-compatible emulator container. On AWS the variable is empty and credentials come
from the IAM role. The integration is the same real S3 API in both places, not a mock.

## 3. Profiling

Computed with pandas (and DuckDB for large files) on the Parquet copy. Datasets above a
row threshold are profiled on a **uniform random sample** (seeded). The profile records
`sampled: true` and the sample size, so the UI and the LLM know the numbers are estimates.
Exact row counts are always computed on the full data.

| Metric | Scope |
|---|---|
| rows, columns, memory estimate | dataset |
| duplicate row count | dataset |
| inferred dtype, semantic type (numeric, categorical, datetime, boolean, text, id) | column |
| missing count and percentage | column |
| unique count, uniqueness ratio | column |
| min, max, mean, median, std, quartiles | numeric columns |
| top-k values with frequencies | categorical columns |
| min/max date, inferred granularity | datetime columns (including parseable strings) |
| **likely ID column** | uniqueness ≈ 1 and name/format heuristics |
| **potential target column** | binary or low-cardinality categorical, or numeric with name hints (`churn`, `target`, `label`, `price`...) |

The stored profile is compact JSON (top-k lists truncated), and it is the only view of the
data the LLM ever sees.

## 4. Safe analytical execution (Phase 4)

```mermaid
flowchart LR
    plan["AnalysisPlan (JSON from LLM)"] --> val{Validator}
    val -- "unknown column / bad op / type mismatch" --> err[ValidationError, fed back to the LLM]
    val -- ok --> comp["Compiler<br/>quoted identifiers from the schema<br/>values as bound parameters"]
    comp --> exec["DuckDB executor<br/>in-memory, one connection per query"]
    exec --> res[Result table, capped rows]
```

DuckDB hardening per execution:

- A new **in-memory** connection per analysis; no persistent DB file, no state shared between users.
- The dataset's Parquet file is downloaded to a temp file and exposed as a single view `dataset`.
- Then `SET enable_external_access = false` and `SET lock_configuration = true`, so the
  query cannot read other files, use the network or change settings.
- `memory_limit` and `threads` are capped. A watchdog calls `connection.interrupt()` when
  the timeout is exceeded. Results are capped to a maximum row count.
- Only SQL produced by our compiler is run. That SQL is always a single `SELECT` over `dataset`.

The application's PostgreSQL database is **never** reachable from this layer.
