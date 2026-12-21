# Data Pipeline

> **Status:** Upload, validation, storage, Parquet normalisation and profiling are
> **implemented**, as is safe analytical execution (section 7).
> Profiling runs synchronously inside the upload request (bounded by the size, row and
> column limits); questions about the data run as background jobs ([jobs.md](jobs.md)).

## 1. Upload flow

The order is chosen so that a failure can never leave a database row pointing at missing
data. Everything that can fail on bad input happens **before** any side effect. Storage writes
happen before the database commit, and they are compensated if the commit fails.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant MW as Body-size middleware
    participant API as FastAPI (DatasetService)
    participant FS as Temp dir (server-named files)
    participant S3 as Object storage
    participant PG as PostgreSQL

    U->>MW: POST /api/v1/datasets/upload (multipart, JWT)
    MW->>MW: Content-Length over limit? 413 immediately. Chunked? count bytes and cut off at the limit
    MW->>API: request
    API->>API: auth, then dataset_id ownership check (404 before reading the file)
    API->>API: sanitise filename (display only), extension and declared-MIME allowlists
    API->>FS: spool to upload.csv / upload.xlsx in 1 MiB chunks, with sha256 and size limit
    API->>FS: sniff content (CSV UTF-8 with no NUL bytes, XLSX zip-bomb/macro/encryption checks)
    Note over API,FS: upload slot held; a child process does the next three steps
    API->>API: parse to Arrow (pyarrow.csv / openpyxl read-only), normalise columns, enforce row/column limits
    API->>FS: write data.parquet (zstd)
    API->>API: profile the Arrow table (pyarrow.compute)
    API->>S3: put original/source.{ext}, then data.parquet (under a fresh version-id prefix)
    API->>PG: lock dataset row (new version) and insert dataset_version, then commit
    alt commit or second write fails
        API->>S3: delete the version prefix (compensation)
        API-->>U: 5xx error, nothing persisted
    end
    API-->>U: 201 {dataset, version incl. schema + profile}
```

Parsing, the Parquet copy and profiling hold the whole table in memory, so they hold an upload
slot and run in a child process forked from the fork server (`app/services/data/processing.py`,
`DATA_ISOLATION=process`, required in production). The child reads the spooled file and writes
`data.parquet` in the request's temporary directory and returns only a small report (row and
column counts, the column schema, the profile); errors come back as the same error codes and
messages. The API process never holds a parsed table, and the child is killed at once if the
slot is lost ([security.md](security.md#7-admission-control-what-it-guarantees-and-where-that-ends)).
Analytical queries read their columns and execute in such a child too.

The size, row and column limits bound the input, not the memory parsing and profiling take:
that grows with the data (types, wide string columns, XLSX shared strings, the profiling
sample). `UPLOAD_MAX_MEMORY_MB` (0 = off, the default) caps the upload child's memory,
counted from its size when it starts; above it the upload answers `422 DATASET_LIMIT_EXCEEDED`
and nothing is stored (tested). Set it from measurements on the target server
([security.md](security.md#8-memory-what-is-limited-and-what-is-not)).

Deletion runs the other way round: the rows are deleted and committed first, then the
objects under `datasets/{dataset_id}/` are removed. In both directions the worst case after a
crash is an **orphaned object** (logged as `orphaned_objects`), never a dangling reference.

## 2. Validation rules

| Check | Rule | Error |
|---|---|---|
| Body size | JSON endpoints: 1 MiB. Upload: `MAX_UPLOAD_SIZE_MB` + 64 KiB multipart overhead. Enforced by middleware on the declared `Content-Length` *and* by counting chunked bytes | `413 FILE_TOO_LARGE` / `413 PAYLOAD_TOO_LARGE` |
| File size | exact per-file check while spooling (`MAX_UPLOAD_SIZE_MB`, default 50) | `413 FILE_TOO_LARGE` |
| Filename | never used on disk or in keys; last path component only, NFKC, control and format characters removed, ≤ 255 chars; display only | n/a |
| Extension | `.csv` or `.xlsx` (case-insensitive). `.xls`, `.xlsm` and anything else are rejected | `415 UNSUPPORTED_FILE_TYPE` |
| Declared MIME | must be plausible for the extension (for example `application/vnd.ms-excel` is accepted for `.csv`, as Windows browsers send it). **Advisory only**: content sniffing decides | `415` |
| CSV content | no ZIP/PDF/image/executable signatures, no NUL bytes, strict UTF-8 (a UTF-8 BOM is allowed) | `415` / `422 MALFORMED_DATASET` |
| XLSX package | ZIP magic; must contain `[Content_Types].xml` and `xl/workbook.xml`; no `vbaProject.bin` (macros); no encrypted entries; ≤ 10,000 parts; ≤ 512 MiB uncompressed; compression ratio ≤ 250 for parts over 1 MiB | `415` / `422` |
| XLSX parsing | openpyxl `read_only=True`, `data_only=True` (cached values; **formulas are never evaluated**), `keep_links=False`, XML parsed through **defusedxml** (entity-expansion attacks refused) | `422 MALFORMED_DATASET` |
| Structure | a ragged CSV row gets a message with **counts only** (Arrow's own message quotes the row); no data rows means `EMPTY_DATASET` | `422` |
| Limits | `DATASET_MAX_ROWS` (1,000,000) and `DATASET_MAX_COLUMNS` (500); XLSX limits are enforced while streaming rows | `422 DATASET_LIMIT_EXCEEDED` |

Error messages never contain file contents, and parser failures are logged by exception
type only.

## 3. Normalisation to Parquet

| Step | CSV | XLSX |
|---|---|---|
| Reader | `pyarrow.csv.read_csv`, delimiter sniffed from the first 64 KiB (`, ; \t \|`), quoted newlines supported | openpyxl streaming rows, first worksheet, first non-blank row is the header; every 100,000 cells become Arrow arrays (the columns are exactly those of one pass over all rows), so memory follows the compact Arrow data rather than one Python object per cell: 362 MiB instead of 668 MiB for the largest file the limits allow (9.4 million cells) |
| Types | inferred by Arrow over the whole file (a late non-numeric value correctly turns a column into text) | cell types kept (numbers, booleans, dates, datetimes, times, durations, text). A column keeps a type only when combining its cells loses nothing: whole numbers with decimals become decimals, dates with datetimes become datetimes at midnight. **Any other mix becomes text, every cell written exactly as it was** (a `0` among dates stays `"0"`, `True` among numbers stays `"True"`); left to itself Arrow would read the 0 as 1970-01-01 or drop a datetime's time. Formulas are never evaluated: a cell without a cached value is missing |
| Missing values | `""`, `NA`, `N/A`, `n/a`, `NULL`, `null`, `NaN`, `nan`, `None`, `#N/A` become null | empty or blank cells become null; blank rows are skipped |
| Columns | names trimmed, whitespace collapsed, control characters removed, max 128 chars; blank names become `column_N`; duplicates (case-insensitive) become `name_2`, `name_3`. The original header is kept as `source_name` | same |
| All-empty column | stored as `string` (not Arrow `null`) for downstream tools | same |

The Parquet file (zstd) is the single source for DuckDB, profiling and ML.
The original upload is kept byte-for-byte for audit and reproducibility.

## 4. Storage layout (S3 / SeaweedFS locally)

```text
s3://{bucket}/
└── datasets/{dataset_id}/versions/{version_id}/
    ├── original/source.{csv|xlsx}    # exact uploaded bytes (sha256 stored in PostgreSQL)
    └── data.parquet                  # normalised, typed copy
    └── jobs/{job_id}/request.json, result.json   # background job question and outcome
# model artifacts are stored by MLflow under mlflow/ in the same bucket
```

- Keys are built **only** from server-generated UUIDs and a fixed extension enum
  (`app/services/storage/keys.py`).
- Defence in depth: every `ObjectStorage` call re-validates its key (relative path, segments
  `[A-Za-z0-9][A-Za-z0-9._-]*`, no `..`, no `\`, no control characters, ≤ 512 chars). An unsafe key
  raises before any network call.
- `delete_prefix` requires a trailing `/`, so `datasets/abc` can never also match `datasets/abcdef…`.
- PostgreSQL stores keys, sizes and hashes. The API never returns keys; clients never address storage.
- **Same code everywhere:** `S3ObjectStorage` (boto3) talks to SeaweedFS locally (custom endpoint,
  path-style, static emulator keys) and to AWS S3 in production (default endpoint, IAM role). See ADR-005.
- The local bucket is created by the one-shot `storage-init` Compose service. On AWS, Terraform
  owns the bucket and the application role has no `CreateBucket` permission.

## 5. Dataset versions are immutable

Each upload creates a new `dataset_versions` row (`version_number` 1, 2, …, unique per dataset,
assigned under a `SELECT … FOR UPDATE` lock on the dataset row). A PostgreSQL `BEFORE UPDATE`
trigger (migration `0003`) rejects any change to a version's identity, file, keys, shape or
schema. Only the profiling fields (`profiling_status`, `profile`, `profiling_error`,
`profiled_at`) may change, so a background job could re-profile. Jobs and models
therefore always refer to exactly the data they were computed from.

## 6. Profiling

Computed with `pyarrow.compute` on the Arrow table already in memory (no re-read, no pandas).

| Metric | Scope | Exact or sampled |
|---|---|---|
| rows, columns, in-memory size | dataset | exact |
| duplicate rows | dataset | sample (exact when not sampled) |
| missing count / % | column | exact |
| min, max, mean | numeric, datetime | exact |
| median, q25, q75, std | numeric | sample |
| unique count / %, top-10 values, 5 sample values | column | sample |
| semantic type: `numeric`, `categorical`, `text`, `datetime`, `boolean`, `id`, `other` | column | sample |
| likely ID | ID-like name with ≥ 95% unique, or text ≥ 99% unique (≥ 20 rows). Unique *integers* without an ID-like name are treated as measurements | sample |
| likely datetime | native date/timestamp, or ≥ 95% of up to 500 text values parse as ISO 8601 (a separator is required) or `%Y/%m/%d`, `%d/%m/%Y`, `%m/%d/%Y`, `%d.%m.%Y` | sample |
| potential target | name hint (`churn`, `churned`, `target`, `label`, `outcome`, `fraud`, …) ranked first, then other binary columns (`yes/no`, `true/false`, `0/1`) | sample |
| warnings | sampled, duplicates, ≥ 50% missing, entirely empty, constant column | n/a |

"Sample" means a **seeded** uniform random sample of `PROFILE_SAMPLE_ROWS` (200,000) rows,
used only when the table is larger. It is reproducible, and the profile says `sampled: true`
with the `sample_size`. Values in the profile are truncated to 100 characters and NaN/∞ are
stored as null (strict JSON), so the profile stays compact metadata rather than a copy of the
data. If profiling fails, the version is still stored with `profiling_status = failed` and
a generic message.

## 7. Safe analytical execution

Implemented: see [analytics-engine.md](analytics-engine.md). In short, a plan is
compiled against `column_schema` into one parameterised `SELECT`. Only the referenced columns of
the version's Parquet copy are loaded into a registered Arrow table, and the query runs in a fresh
in-memory DuckDB with no file, network or extension access, locked configuration, and memory,
thread, time and row limits. The application's PostgreSQL database is **never** reachable
from this layer.
