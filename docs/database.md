# Database (PostgreSQL)

> **Status:** the production design below is implemented as configuration and scripts and
> verified locally in a throwaway cluster (`scripts/verify_database_setup.py`). The
> development stack keeps its simpler single-owner setup; no existing database was changed.

## 1. Identities and privileges

| Role | Used by | May | May not |
|---|---|---|---|
| `ada_migrator` | the one-shot `migrate` service (`MIGRATION_DATABASE_URL`) | own the application database and its schema; run Alembic | reach MLflow's database |
| `ada_app` | the API and the workers (`DATABASE_URL`) | read and write rows (`SELECT`, `INSERT`, `UPDATE`, `DELETE`) | create, alter, drop or truncate anything; create schemas; reach MLflow's database |
| `ada_mlflow` | the MLflow server | own its own database (MLflow migrates it at start-up) | reach the application's database |
| `POSTGRES_USER` (superuser) | administration and backups only, over the container's local socket | everything | — (never used by a service) |

None of the three roles is a superuser or may create databases, roles or replication
connections; each has a connection limit (`ada_app` 20, `ada_mlflow` 10, `ada_migrator` 5).
`PUBLIC` may connect to neither database and create nothing in either `public` schema. The
application role gets its rights on every table the migrator creates through **default
privileges**, so a new migration needs no extra grant. The application never runs DDL (no
schema change outside `migrations/`). The roles and databases are created once, when an empty
data directory is initialised, by
[`infrastructure/docker/postgres/production/01-roles-and-databases.sh`](../infrastructure/docker/postgres/production/01-roles-and-databases.sh);
passwords come from the environment (SSM on AWS) and reach `psql` as quoted variables.
Its last step leaves a **completion marker** (a comment on the `ada` database). The image runs
the init scripts on a temporary server that answers on its socket only, then stops it and
starts the final server, which listens on TCP and reads production.conf: on AWS the first
deployment waits for the final server
([`wait-final-server.sh`](../infrastructure/docker/postgres/wait-final-server.sh): an answer over
TCP and a session showing `listen_addresses` set, bounded), and the production health check asks
over TCP. It then reads the marker and runs
[`infrastructure/docker/postgres/check-setup.sql`](../infrastructure/docker/postgres/check-setup.sql):
the final server, the roles' attributes and memberships, the owners, CONNECT, the schemas'
CREATE, the application's default privileges and production.conf's settings in effect, one
line per difference. A volume without the marker (an interrupted first start) or set up otherwise is
refused, never dropped ([aws.md](aws.md#8-a-new-host-and-every-boot)).

The migration version table (`alembic_version`) is created by the migrator, so the default
privileges would let the application write it. `migrations/env.py` takes those rights back
at the end of every migration run, in the same transaction, when the `ada_app` role exists:
the application can read the version, not change it (verified, also in a restored copy).
No migration has to know about roles; the development stack has no `ada_app` and is
unaffected.

## 2. Connections

| Process | Pool (`size + overflow`) |
|---|---|
| API (one process) | 5 + 5 (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`) |
| worker | 3 + 2 |
| MLflow server (one web process) | 3 + 2 (`MLFLOW_SQLALCHEMYSTORE_POOL_SIZE`, `_MAX_OVERFLOW`) |
| migrate (one-shot) | 1 |
| **total, at most** | **21** of `max_connections = 40` (3 more reserved for administration) |

The defaults of the development stack (5 + 10 per process) are unchanged; the production-like
stack (`infrastructure/docker/compose.prodlike.yml`) uses the values above.

The total holds for the single-server architecture because each service is one process with
one pool: the API is one uvicorn process (no `--workers`); the worker is one Celery process
whose job threads (`CELERY_WORKER_CONCURRENCY`) share its pool; the MLflow server runs one web
worker (`MLFLOW_WORKERS=1`). The child processes that run heavy steps (training, upload
processing, queries) open no database connection. Adding API processes or workers adds their
pools: keep the sum under `max_connections` minus the reserve, and each role under its
connection limit. The memory benchmark samples the connections actually open
([testing.md §6](testing.md#6-memory-and-capacity-benchmark-production-like-stack)).

## 3. Memory budget (one 4 GiB server)

[`infrastructure/docker/postgres/production.conf`](../infrastructure/docker/postgres/production.conf),
included by the cluster's `postgresql.conf`:

| Setting | Value | Memory |
|---|---|---|
| `shared_buffers` | 256MB | the database's own cache, allocated at start |
| `work_mem` | 4MB | per sort or hash, per connection; at most 21 connections |
| `maintenance_work_mem` | 64MB | index builds, manual `VACUUM` |
| `autovacuum_work_mem` | 32MB | per autovacuum worker (3) |
| `temp_buffers` | 8MB | per session, only when temporary tables are used |
| `effective_cache_size` | 1GB | a planner hint about the OS cache, not an allocation |

These are budgets, not a bound: PostgreSQL has no setting that caps a server's memory.
`work_mem` applies to each sort or hash step of a query, a query can run several at once,
hash steps may use `hash_mem_multiplier` (2) times `work_mem`, and parallel workers
(`max_parallel_workers_per_gather`, 2 by default) each get their own. An **estimate** for this
application: 256 MB of shared buffers, plus about 8 MB per active connection (two steps of
4 MB) for 21 connections, plus three autovacuum workers at 32 MB and one maintenance task at
64 MB, is about 0.6 GB; many connections running large multi-step queries at once would
need more. The application's own queries are short lookups and small writes (analytical
queries run in DuckDB, not here), so typical use is 300–450 MB, mostly the shared buffers.
The hard ceiling is the container's memory limit: past it the kernel stops a PostgreSQL
process, and PostgreSQL recovers from its WAL without losing a committed transaction. The
production configuration's real share on the server is measured as part of the 4 GiB
acceptance run ([testing.md §6](testing.md#6-memory-and-capacity-benchmark-production-like-stack)).
A 2 GiB server cannot spare this next to the application (the 2 GiB benchmark gave PostgreSQL
32 MB of shared buffers and still ran out of room).

## 4. Durability

`fsync`, `synchronous_commit` and `full_page_writes` are on (the defaults, stated in
`production.conf` so that no one turns them off for speed): a committed transaction is on
disk before the client hears so, and a crash cannot leave a torn page. New clusters are
initialised with **data checksums** (`POSTGRES_INITDB_ARGS=--data-checksums`), so storage
corruption is detected rather than read. `wal_level = replica` keeps the option of a
replica or continuous archiving later. No statement or bound value is logged.

## 5. Storage

The data directory is a named Docker volume locally and, on AWS, on the server's encrypted
EBS volume ([aws.md](aws.md)). It is never on the container's writable layer and never
deleted by a deployment: containers are replaced, the volume stays.

## 6. Migrations

Alembic runs once per deployment, before the API and the workers start (the `migrate`
service), as `ada_migrator`: `migrations/env.py` uses `MIGRATION_DATABASE_URL` when it is set
and `DATABASE_URL` otherwise (the development stack, the tests). The API and the workers do
not have the migrator's password.

## 7. Backup and restore

- [`backup.sh`](../infrastructure/docker/postgres/backup.sh), inside the postgres container (as
  the postgres user on the AWS host, files 0640 in a 0750 folder that `prepare-backups.sh`
  gives to postgres; [aws.md](aws.md#10-backups-and-restores)), with the database superuser,
  writes three files per database under one name,
  `<db>-<UTC time stamp>-<six random hex digits>`: the `pg_dump` (custom format), a
  **manifest** with every table's row count, and the **checksums** of both. Two backups never
  share a name, and one backup runs at a time per folder (a lock that ends with the process;
  a second run refuses and changes nothing). The counts come from the dump's own snapshot: one
  session exports a snapshot and holds it open while `pg_dump --snapshot` and the counts read
  it, so they describe exactly the dumped data. Before the files get their final names the
  dump must read end to end and hold data for every table of the manifest; the checksum file
  is written last, so a backup is complete only when it exists.
- [`verify-backup.sh`](../infrastructure/docker/postgres/verify-backup.sh) is the **restore
  drill**, run in a one-off container of the postgres image (never the live server's): it
  checks that the checksums list exactly the dump and the manifest and match, starts a private
  server in a temporary directory, restores the whole dump in one transaction, compares every
  table's row count with the manifest (and that there is no other table), and checks the
  checksums again at the end. A backup that passes gets a `.verified` file holding the
  checksum of the `.sha256` it verified, so the marker belongs to exactly those files. The
  drill proves that the backup restores and that every table has its rows; it does not
  compare values (`verify_database_setup.py` does, against the live database). Run it after
  every backup (on the acceptance host, `ada-backup.sh` runs both, daily and before every
  deploy).
- **Retention** (in `backup.sh`): complete backups older than `BACKUP_KEEP_DAYS` (14) are
  removed, except the newest `BACKUP_KEEP_MIN` (3) and the newest verified one, which are
  always kept; backups that keep failing therefore never empty the folder. A `.verified` that
  does not match its backup's files (stale, copied, or written by an older version) counts
  for nothing and is reported. Backups named by an older `backup.sh` (`<db>-<time stamp>`) are
  kept and removed by the same rules. Half-written leftovers (`*.partial`) go after a day.
- [`restore.sh`](../infrastructure/docker/postgres/restore.sh) restores into a **new**
  database and refuses an existing one, so a live database is never overwritten. It requires
  the backup's checksums and manifest: the checksums must list exactly the dump and the
  manifest and match, and the row counts are read from a copy of the manifest checked again.
  A dump without them (an older `backup.sh`, or a copied file) is refused unless
  `--allow-unverified` comes first, and then restored without those checks (checksums that are
  there and do not match are refused even then). It reports whether the drill passed this
  backup, ignoring a `.verified` that does not match. It creates the database **closed** (no
  `CONNECT` for `PUBLIC`, the application or the owner), restores in **one transaction**
  (everything or nothing), compares the row counts with the manifest, and only then grants
  `CONNECT` as the production setup does. Inside the database, schema, table and default privileges come from the dump exactly as
  they were (verified by comparing them). After a failure the database stays closed (empty, if
  the restore itself failed) and the script says how to drop it; it never drops anything.
  Switching the application to a restored database is a deliberate step.
- Off the server (implemented, validated locally; not provisioned): after the drill passes,
  `infrastructure/aws/bin/backup_to_s3.py` uploads the dump, the manifest, the checksums and
  the marker to an S3 bucket of their own, each with `If-None-Match: *` and its SHA-256. The
  bucket's policy lets the server only add objects (no replace, delete, read or list), with
  versioning, Object Lock and a separate MFA-protected role for restores;
  `scripts/aws/restore-drill.sh` downloads the newest backup and runs the drill again off the
  server ([aws.md](aws.md#10-backups-and-restores), ADR-035). MLflow's artifacts are already in
  S3. Continuous WAL archiving (point-in-time recovery) is not planned for one server.

## 8. Development and tests

The development stack's PostgreSQL keeps one owner role and creates `<db>_test` for the test
suite and `mlflow` ([`init/01-create-databases.sh`](../infrastructure/docker/postgres/init/01-create-databases.sh);
`CREATE_TEST_DATABASE=false` skips the test database). Production clusters use
`production/` instead and never have a test database.

## 9. Verification

`python scripts/verify_database_setup.py` (Docker and the backend dev image) starts a
throwaway cluster from `production/` with data checksums and `production.conf`, its data in
memory on its own network, and removes both at the end. It checks 79 things:

- the migrations as `ada_migrator` (every table owned by it);
- the application's own repositories as `ada_app` (a user, a dataset and version with the
  immutability trigger, a job claimed and succeeded with the state-machine trigger, a
  cascading delete); that `ada_app` reads the migration version but cannot change it, and
  cannot create, alter, drop or truncate a table, create a schema or connect to MLflow's
  database;
- the roles' attributes and connection limits; that no test database exists; `PUBLIC`
  rights; the durability settings and checksums; that `ada_mlflow` manages its own database;
- the init script's completion marker, as the first deployment expects it; `check-setup.sql`
  silent on the cluster as set up, then each of 16 misconfigurations made on it (PUBLIC or
  MLflow's CONNECT to the application's database, a role with CREATEDB or BYPASSRLS or a member
  of another, another owner, production.conf overridden by `ALTER SYSTEM`, md5 passwords,
  `synchronous_commit` off, CREATE on a schema, a default privilege missing or added, a
  database or schema missing) reported, and silent again once each was put back;
- **the image's start as the first deployment meets it**: a second cluster whose init server is
  held open a few seconds (one more init script): its socket answers, TCP does not, and the
  marker is already there; `check-setup.sql` refuses it (the init server, production.conf not
  read); `wait-final-server.sh` times out on it saying so, then returns only once the final
  server is up (TCP, `listen_addresses`, `shared_buffers` 256MB, the setup check silent);
- **representative data**: rows in every application table written through the application's
  models and repositories (users; datasets with two versions each, JSON schemas and profiles,
  non-ASCII text; jobs in every state through the state machine; models with JSON plans), and
  MLflow's own schema, created by MLflow, with experiments, runs, parameters and metrics;
- **backup and recovery**: `backup.sh` writes dumps, manifests whose counts equal the live
  tables, and checksums; two backups in a row get different names; a backup refuses while
  another one holds the folder's lock; the restore drill passes for both databases in a
  separate throwaway container, its marker holds the checksum of the files it verified, and
  it rejects a tampered backup; `restore.sh` restores both databases with every table
  identical (row count and a checksum of every row's text) and the privileges exactly as
  backed up, and reports the drill's result (ignoring a stale marker); `ada_app` can use the
  restored database and still cannot change its migration version; a restore over an
  existing database is refused; a dump without checksums and manifest is refused unless
  `--allow-unverified`, and so are checksums that leave the manifest out; a truncated dump
  restored with `--allow-unverified` leaves a database that neither `ada_app` nor its owner
  can connect to, with no table in it; a backup whose checksums do not match is refused
  before any database is created; retention keeps the newest two complete backups and the
  newest verified one (not a backup whose marker is stale), older names included, and
  removes the rest.
