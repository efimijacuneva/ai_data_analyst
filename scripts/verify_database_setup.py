"""Verify the production database design in a throwaway PostgreSQL (docs/database.md).

Standard library only (Python 3.10+); needs Docker and the backend dev image
(`docker compose build api`). Nothing existing is touched: it starts its own PostgreSQL
container with its data in memory (tmpfs) on its own network, and removes both at the end.

    python scripts/verify_database_setup.py

1. a cluster from infrastructure/docker/postgres/production/ with data checksums and
   production.conf (memory budget, durability settings), random passwords never printed
2. the migrations, as the schema owner ada_migrator (MIGRATION_DATABASE_URL)
3. the application's repositories as ada_app: users, datasets and versions (the immutability
   trigger), a job's life (claim, success; the state-machine trigger), a cascading delete
4. what ada_app cannot do: create, alter, drop or truncate tables, change the migration
   version, reach MLflow's database
5. roles, databases (no test database), settings and PUBLIC rights, from the catalogue; the init
   script's completion marker; postgres/check-setup.sql (what bootstrap.sh runs) silent on the
   cluster as set up, and reporting each misconfiguration made on it (then put back); a second
   cluster's start held on the image's init server: the marker there before the final server,
   the setup check refusing it, wait-final-server.sh timing out on it and returning only with
   the final server (TCP, production.conf)
6. representative data: every application table through the application's models and
   repositories (jobs in every state), and MLflow's own schema with experiments and runs
7. backup.sh (dump, manifest of row counts from the same snapshot, checksums; one backup at
   a time per folder; never two with one name); the restore drill (verify-backup.sh) in a
   separate throwaway container, its marker bound to the files it verified; restore.sh of
   both databases, compared table by table (row count and a checksum of the content), with
   the verification reported and a stale marker ignored; a backup without checksums and
   manifest, or with checksums that leave the manifest out, is refused; a truncated dump
   restored with --allow-unverified leaves a closed, empty database; a tampered backup is
   refused; retention keeps the newest complete and the newest verified backups (a stale
   marker counts for nothing), older backup.sh names included

Exit code: 0 = every check passed, 1 = a check failed, 2 = the check could not run.
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POSTGRES = ROOT / "infrastructure" / "docker" / "postgres"
BACKEND_IMAGE = "ai-data-analyst-backend:dev"
POSTGRES_IMAGE = "postgres:17-alpine"
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' - ' + detail if detail else ''}", flush=True)


def docker(*args: str, env: dict[str, str] | None = None, stdin: str | None = None,
           check_ok: bool = True) -> subprocess.CompletedProcess[str]:  # fmt: skip
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                            input=stdin, env={**os.environ, **(env or {})})  # fmt: skip
    if check_ok and result.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr.strip()[-600:]}")
    return result


def psql(container: str, sql: str, database: str = "postgres") -> str:
    out = docker("exec", container, "psql", "-U", "ada_admin", "-d", database, "-tA",
                 "-v", "ON_ERROR_STOP=1", "-c", sql)  # fmt: skip
    return out.stdout.strip()


# Per table "name:rows:md5 of every row's text": equal results = equal content.
FINGERPRINTS = r"""
SELECT format('SELECT %L || '':'' || count(*) || '':'' || '
              'md5(coalesce(string_agg(t::text, ''|'' ORDER BY t::text), ''none'')) FROM %I.%I t',
              tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
"""


# Who may do what: the schema, every table and sequence, and the default privileges.
PRIVILEGES = ("SELECT 'schema:' || coalesce(nspacl::text, '') FROM pg_namespace WHERE nspname = 'public' "
              "UNION ALL SELECT relname || ':' || coalesce(relacl::text, '') FROM pg_class "
              "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S') "
              "UNION ALL SELECT 'default:' || defaclrole::regrole::text || ':' || defaclobjtype::text || ':' || "
              "defaclacl::text FROM pg_default_acl ORDER BY 1")  # fmt: skip


SETUP_CHECK = ("psql", "-U", "ada_admin", "-d", "postgres", "-qtAX", "-v", "ON_ERROR_STOP=1", "-f",
               "/scripts/check-setup.sql")  # fmt: skip
# What bootstrap.sh refuses (check-setup.sql): each made wrong on the real cluster, the check's
# report, then put back. (database, the change, its reversal, what the check must say)
MISCONFIGURATIONS = [
    ("postgres", "GRANT CONNECT ON DATABASE ada TO PUBLIC", "REVOKE ALL ON DATABASE ada FROM PUBLIC",
     "CONNECT is not as set up"),
    ("postgres", "GRANT CONNECT ON DATABASE ada TO ada_mlflow", "REVOKE CONNECT ON DATABASE ada FROM ada_mlflow",
     "CONNECT is not as set up"),
    ("postgres", "ALTER ROLE ada_app CREATEDB", "ALTER ROLE ada_app NOCREATEDB", "the three roles are not as created"),
    ("postgres", "ALTER ROLE ada_app BYPASSRLS", "ALTER ROLE ada_app NOBYPASSRLS", "the three roles are not as created"),
    ("postgres", "GRANT ada_migrator TO ada_app", "REVOKE ada_migrator FROM ada_app", "a role is a member of another role"),
    ("postgres", "ALTER DATABASE ada OWNER TO ada_admin", "ALTER DATABASE ada OWNER TO ada_migrator",
     "the databases have other owners"),
    ("postgres", "ALTER SYSTEM SET work_mem = '8MB'", "ALTER SYSTEM RESET work_mem", "production.conf is not in effect"),
    ("postgres", "ALTER SYSTEM SET password_encryption = 'md5'", "ALTER SYSTEM RESET password_encryption",
     "passwords are not scram-sha-256"),
    ("postgres", "ALTER SYSTEM SET synchronous_commit = 'off'", "ALTER SYSTEM RESET synchronous_commit",
     "durability or data checksums are off"),
    ("ada", "GRANT CREATE ON SCHEMA public TO ada_app", "REVOKE CREATE ON SCHEMA public FROM ada_app",
     "the application schema is not as set up"),
    ("ada", "GRANT CREATE ON SCHEMA public TO PUBLIC", "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
     "the application schema is not as set up"),
    ("ada", "ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public REVOKE DELETE ON TABLES FROM ada_app",
     "ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public GRANT DELETE ON TABLES TO ada_app",
     "the application's default privileges are not as set up"),
    ("ada", "ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public GRANT TRUNCATE ON TABLES TO ada_app",
     "ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public REVOKE TRUNCATE ON TABLES FROM ada_app",
     "the application's default privileges are not as set up"),
    ("mlflow", "GRANT CREATE ON SCHEMA public TO PUBLIC", "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
     "the MLflow schema is not as set up"),
    # A check that cannot run stops psql: bootstrap.sh refuses that too.
    ("postgres", "ALTER DATABASE mlflow RENAME TO mlflow_gone", "ALTER DATABASE mlflow_gone RENAME TO mlflow",
     'database "mlflow" does not exist'),
    ("ada", "ALTER SCHEMA public RENAME TO elsewhere", "ALTER SCHEMA elsewhere RENAME TO public",
     'schema "public" does not exist'),
]  # fmt: skip
INIT_MARKER = re.search(r'^INIT_MARKER="(.*)"$', (ROOT / "infrastructure" / "aws" / "bin" / "bootstrap.sh")
                        .read_text(), re.M)  # fmt: skip


def setup_check(container: str) -> tuple[int, str]:
    result = docker("exec", container, *SETUP_CHECK, check_ok=False)
    return result.returncode, (result.stdout + result.stderr).strip()


MARKER_QUERY = ("SELECT coalesce(shobj_description((SELECT oid FROM pg_database WHERE datname = 'ada'), "
                "'pg_database'), '')")  # fmt: skip


def init_server_race(network: str, passwords: dict[str, str]) -> None:
    """The image's start on an empty volume, as bootstrap.sh meets it: the init scripts run on a
    temporary server that answers on its socket only, then it stops and the final server starts.
    One more init script holds that temporary server for a few seconds, so the window is there
    to be seen every time: the marker is already written, the setup check refuses it, and
    wait-final-server.sh returns only with the final server."""
    container = f"ada-dbcheck-init-{uuid.uuid4().hex[:8]}"
    initdb = Path(tempfile.mkdtemp(prefix="ada-initdb-"))
    try:
        shutil.copy(POSTGRES / "production" / "01-roles-and-databases.sh", initdb)
        (initdb / "99-hold-the-init-server.sh").write_bytes(b"sleep 8\n")  # LF: the image's shell reads it
        docker("run", "-d", "--name", container, "--network", network,
               "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
               "-e", "POSTGRES_USER=ada_admin", "-e", "POSTGRES_DB=postgres",
               "-e", "POSTGRES_INITDB_ARGS=--data-checksums", *sum((["-e", n] for n in passwords), []),
               "-v", f"{initdb.as_posix()}:/docker-entrypoint-initdb.d:ro",
               "-v", f"{(POSTGRES / 'production.conf').as_posix()}:/etc/postgresql/production.conf:ro",
               "-v", f"{POSTGRES.as_posix()}:/scripts:ro", POSTGRES_IMAGE, env=passwords)  # fmt: skip

        def ready(*tcp: str) -> bool:
            return docker("exec", container, "pg_isready", "-q", *tcp, "-U", "ada_admin", "-d", "postgres",
                          check_ok=False).returncode == 0  # fmt: skip

        seen_init = False
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:  # the init server: the socket answers, TCP does not
            if ready() and not ready("-h", "127.0.0.1"):
                marker = docker("exec", container, "psql", "-U", "ada_admin", "-d", "postgres", "-tAX", "-c",
                                MARKER_QUERY, check_ok=False).stdout.strip()  # fmt: skip
                if INIT_MARKER is not None and marker == INIT_MARKER.group(1):
                    seen_init = True
                    break
            time.sleep(0.2)
        check("the image's init server answers on its socket only, the marker already written", seen_init)
        if not seen_init:
            return
        code, report = setup_check(container)
        check("check-setup.sql refuses the init server (not the final one, production.conf not read)",
              "the image's init server answered, not the final one" in report
              and "production.conf is not in effect" in report, report.replace(chr(10), " | ")[-200:])  # fmt: skip
        early = docker("exec", container, "sh", "/scripts/wait-final-server.sh", "1", check_ok=False)
        check("wait-final-server.sh times out on the init server, saying what it saw", early.returncode == 1
              and "not up within 1 s (last seen: only the image's init server answers" in early.stderr,
              early.stderr.strip()[-200:])  # fmt: skip
        waited = docker("exec", container, "sh", "/scripts/wait-final-server.sh", "120", check_ok=False)
        final = (ready("-h", "127.0.0.1"),
                 psql(container, "SHOW listen_addresses"), psql(container, "SHOW shared_buffers"))  # fmt: skip
        code, report = setup_check(container)
        check("wait-final-server.sh returns once the final server is up: TCP, production.conf, the setup",
              waited.returncode == 0 and final == (True, "*", "256MB") and code == 0 and report == "",
              f"exit {waited.returncode}, {final}, check: {report[-120:]}")  # fmt: skip
    finally:
        docker("rm", "-f", container, check_ok=False)  # its own container; the data was in memory
        shutil.rmtree(initdb, ignore_errors=True)


def change(container: str, database: str, sql: str) -> None:
    psql(container, sql, database)
    if sql.startswith("ALTER SYSTEM"):
        psql(container, "SELECT pg_reload_conf()")
        time.sleep(0.5)  # the reload is a signal; new sessions read the file after it


def fingerprints(container: str, database: str) -> list[str]:
    out = docker("exec", "-i", container, "psql", "-U", "ada_admin", "-d", database, "-tAX",
                 "-v", "ON_ERROR_STOP=1", stdin=FINGERPRINTS)  # fmt: skip
    return out.stdout.split()


def as_role(container: str, role: str, password: str, database: str,
            sql: str) -> subprocess.CompletedProcess[str]:  # fmt: skip
    return docker("exec", "-e", "PGPASSWORD", container, "psql", "-h", "127.0.0.1", "-U", role,
                  "-d", database, "-tA", "-v", "ON_ERROR_STOP=1", "-c", sql,
                  env={"PGPASSWORD": password}, check_ok=False)  # fmt: skip


# Run in the backend image as ada_app: the application's own code paths, then forbidden ones.
APP_EXERCISE = r'''
import json, sys, uuid
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.db.models.job import Job, JobStatus
from app.db.models.user import User
from app.db.repositories.datasets import DatasetRepository
from app.db.repositories.jobs import JobRepository
from app.db.repositories.users import UserRepository

url, mlflow_url = sys.argv[1], sys.argv[2]
db = Database(url, pool_size=2, max_overflow=0)
out = {}
with db.session() as s:
    user = User(email=f"check-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x")
    UserRepository(s).add(user)
    dataset = Dataset(owner_id=user.id, name="check")
    DatasetRepository(s).add(dataset)
    s.flush()
    version = DatasetVersion(dataset_id=dataset.id, version_number=1, original_filename="a.csv",
        file_format="csv", content_type="text/csv", size_bytes=1, sha256="0" * 64,
        original_object_key="k", parquet_object_key="p", parquet_size_bytes=1, row_count=1,
        column_count=1, column_schema=[], profiling_status="completed")
    DatasetRepository(s).add_version(version)
    job = Job(owner_id=user.id, dataset_id=dataset.id, dataset_version_id=version.id,
              job_type="analysis", workflow_id=uuid.uuid4())
    JobRepository(s).add(job)
    s.commit()
    job_id, version_id, dataset_id = job.id, version.id, dataset.id
    jobs = JobRepository(s)
    out["enqueue"] = jobs.mark_enqueued(job_id, "task-1")
    out["claim"] = jobs.claim(job_id, task_id="task-1", worker="check", attempt=0) is not None
    out["succeed"] = jobs.succeed(job_id, result_reference="r", model_id=None, mlflow_run_id=None) == JobStatus.SUCCEEDED
    s.commit()
    try:
        s.execute(text("UPDATE dataset_versions SET row_count = 2 WHERE id = :id"), {"id": version_id})
        s.commit()
        out["version_immutable"] = False
    except DBAPIError:
        s.rollback()
        out["version_immutable"] = True
    try:
        s.execute(text("UPDATE jobs SET status = 'queued' WHERE id = :id"), {"id": job_id})
        s.commit()
        out["job_states_enforced"] = False
    except DBAPIError:
        s.rollback()
        out["job_states_enforced"] = True
    s.expunge_all()  # the cascade below removes rows these objects stand for
    DatasetRepository(s).delete(s.get(Dataset, dataset_id))
    s.commit()
    out["cascade_delete"] = s.execute(text("SELECT count(*) FROM jobs WHERE id = :id"), {"id": job_id}).scalar() == 0
    out["reads_the_migration_version"] = bool(s.execute(text("SELECT version_num FROM alembic_version")).scalar())
    for name, sql in {"create_table": "CREATE TABLE intruder (x int)",
                      "alter_table": "ALTER TABLE users ADD COLUMN intruder int",
                      "drop_table": "DROP TABLE jobs",
                      "truncate": "TRUNCATE users",
                      "create_schema": "CREATE SCHEMA intruder",
                      "update_migration_version": "UPDATE alembic_version SET version_num = 'x'",
                      "insert_migration_version": "INSERT INTO alembic_version VALUES ('x')",
                      "delete_migration_version": "DELETE FROM alembic_version"}.items():
        try:
            s.execute(text(sql)); s.commit()
            out["denied_" + name] = False
        except DBAPIError as exc:
            s.rollback()
            out["denied_" + name] = "permission denied" in str(exc.orig) or "must be owner" in str(exc.orig)
try:
    Database(mlflow_url, pool_size=1, max_overflow=0).ping()
    out["denied_mlflow_database"] = False
except OperationalError as exc:
    out["denied_mlflow_database"] = "permission denied" in str(exc)
print(json.dumps(out))
'''

# Representative rows in every application table, as ada_app through the application's
# models and repositories: users, datasets with two versions each (JSON schemas and profiles,
# non-ASCII text), jobs in every state through the state machine, models with JSON plans.
APP_DATA = r'''
import sys, uuid
from datetime import UTC, datetime
from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.db.models.job import Job, JobStatus
from app.db.models.ml_model import MLModel
from app.db.models.user import User
from app.db.repositories.jobs import JobRepository

db = Database(sys.argv[1], pool_size=2, max_overflow=0)
schema = [{"name": n, "source_name": n.title(), "dtype": t} for n, t in
          (("region", "string"), ("revenue", "double"), ("units", "int64"), ("day", "date32[day]"))]
with db.session() as s:
    jobs = JobRepository(s)
    for u in range(8):
        user = User(email=f"user{u}@example.com", hashed_password="$argon2id$v=19$" + "a" * 60)
        s.add(user)
        s.flush()
        for d in range(3):
            dataset = Dataset(owner_id=user.id, name=f"Sales {u}-{d}",
                              description="Zürich – ventes T3" if d == 0 else None)
            s.add(dataset)
            s.flush()
            versions = []
            for number in (1, 2):
                version = DatasetVersion(
                    dataset_id=dataset.id, version_number=number, original_filename=f"sales-{number}.csv",
                    file_format="csv", content_type="text/csv", size_bytes=1000 * number,
                    sha256=uuid.uuid4().hex * 2, original_object_key=f"datasets/{dataset.id}/{number}/a.csv",
                    parquet_object_key=f"datasets/{dataset.id}/{number}/data.parquet",
                    parquet_size_bytes=700 * number, row_count=250 * number, column_count=len(schema),
                    column_schema=schema, profiling_status="completed",
                    profile={"columns": [{"name": c["name"], "null_count": number} for c in schema]},
                    profiled_at=datetime.now(UTC))
                s.add(version)
                s.flush()
                versions.append(version)
            for state in ("queued", "running", "succeeded", "failed", "cancelled"):
                job = Job(owner_id=user.id, dataset_id=dataset.id, dataset_version_id=versions[-1].id,
                          job_type="ml" if state == "succeeded" else "analysis", workflow_id=uuid.uuid4())
                jobs.add(job)
                s.commit()
                if state == "queued":
                    continue
                jobs.mark_enqueued(job.id, f"task-{job.id}")
                jobs.claim(job.id, task_id=f"task-{job.id}", worker="check", attempt=0)
                if state == "succeeded":
                    model = MLModel(
                        owner_id=user.id, dataset_id=dataset.id, dataset_version_id=versions[-1].id,
                        workflow_id=job.workflow_id, plan_version="1.0", task_type="classification",
                        target_column="region", model_family="random_forest_classifier",
                        selection_metric="f1_macro", plan={"task_type": "classification"},
                        feature_schema=[{"name": "units", "dtype": "int64"}], class_labels=["north", "south"],
                        test_metrics={"f1_macro": 0.81}, evaluation={"rows_used": 480, "warnings": []},
                        mlflow_experiment_id="1", mlflow_run_id=uuid.uuid4().hex,
                        artifact_sha256=uuid.uuid4().hex * 2, artifact_size_bytes=123456,
                        app_version="check", created_at=datetime.now(UTC))
                    s.add(model)
                    s.flush()
                    jobs.succeed(job.id, result_reference=f"results/{job.id}.json", model_id=model.id,
                                 mlflow_run_id=model.mlflow_run_id)
                elif state == "failed":
                    jobs.fail(job.id, sources={JobStatus.RUNNING}, code="QUERY_TIMEOUT",
                              message="The analysis took too long.")
                elif state == "cancelled":
                    jobs.cancel(job.id, sources={JobStatus.RUNNING})
                s.commit()
print("ok")
'''

# MLflow's own schema (created by MLflow, as ada_mlflow) with experiments, runs, parameters,
# metrics and tags: what the MLflow database holds in production.
MLFLOW_DATA = r'''
import sys
from mlflow import MlflowClient

client = MlflowClient(tracking_uri=sys.argv[1])
for e in range(2):
    experiment = client.create_experiment(f"check-{e}")
    for r in range(4):
        run = client.create_run(experiment, run_name=f"run-{r}", tags={"ada.model_id": f"m-{e}-{r}"})
        client.log_param(run.info.run_id, "model_family", "random_forest_classifier")
        for step in range(3):
            client.log_metric(run.info.run_id, "validation_f1_macro", 0.5 + step / 10, step=step)
        client.set_terminated(run.info.run_id)
print("ok")
'''


def main() -> int:
    suffix = uuid.uuid4().hex[:8]
    network, container = f"ada-dbcheck-{suffix}", f"ada-dbcheck-pg-{suffix}"
    passwords = {name: secrets.token_hex(16) for name in
                 ("POSTGRES_PASSWORD", "ADA_MIGRATOR_PASSWORD", "ADA_APP_PASSWORD",
                  "ADA_MLFLOW_PASSWORD")}  # fmt: skip
    host = f"{container}:5432"
    app_url = f"postgresql+psycopg://ada_app:{passwords['ADA_APP_PASSWORD']}@{host}/ada"
    try:
        docker("network", "create", network)
        print("1. A production cluster in a throwaway container (data in memory)")
        docker("run", "-d", "--name", container, "--network", network,
               "--tmpfs", "/var/lib/postgresql/data:rw,size=512m",
               "-e", "POSTGRES_USER=ada_admin", "-e", "POSTGRES_DB=postgres",
               "-e", "POSTGRES_INITDB_ARGS=--data-checksums", *sum((["-e", n] for n in passwords), []),
               "-v", f"{(POSTGRES / 'production').as_posix()}:/docker-entrypoint-initdb.d:ro",
               "-v", f"{(POSTGRES / 'production.conf').as_posix()}:/etc/postgresql/production.conf:ro",
               "-v", f"{POSTGRES.as_posix()}:/scripts:ro", POSTGRES_IMAGE,
               env=passwords)  # fmt: skip
        deadline = time.monotonic() + 90
        while True:  # ready = the final server, which reads production.conf
            probe = docker("exec", container, "psql", "-U", "ada_admin", "-d", "postgres", "-tA",
                           "-c", "SHOW shared_buffers", check_ok=False)  # fmt: skip
            if probe.returncode == 0 and probe.stdout.strip() == "256MB":
                break
            if time.monotonic() > deadline:
                raise RuntimeError("the cluster did not come up with production.conf")
            time.sleep(1)
        check("cluster started with production.conf", True)

        print("2. Migrations as the schema owner")
        migrator = f"postgresql+psycopg://ada_migrator:{passwords['ADA_MIGRATOR_PASSWORD']}@{host}/ada"
        migrate_env = {"DATABASE_URL": app_url, "MIGRATION_DATABASE_URL": migrator,
                       "JWT_SECRET": secrets.token_hex(32), "AWS_S3_BUCKET": "unused-here",
                       "ADMISSION_STORE": "memory"}  # fmt: skip
        migrated = docker("run", "--rm", "--network", network, "-v", f"{(ROOT / 'backend').as_posix()}:/app:ro",
                          "-w", "/app", *sum((["-e", n] for n in migrate_env), []), BACKEND_IMAGE,
                          "alembic", "upgrade", "head", env=migrate_env, check_ok=False)  # fmt: skip
        check("alembic upgrade head as ada_migrator", migrated.returncode == 0, migrated.stderr.strip()[-200:]
              if migrated.returncode else "")  # fmt: skip
        owners = psql(container, "SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'public'", "ada")
        check("every table is owned by ada_migrator", owners == "ada_migrator", owners)

        print("3-4. The application's work as ada_app, and what it cannot do")
        mlflow_url = f"postgresql+psycopg://ada_app:{passwords['ADA_APP_PASSWORD']}@{host}/mlflow"
        run_env = {"PYTHONDONTWRITEBYTECODE": "1"}
        exercise = docker("run", "--rm", "-i", "--network", network, "-v", f"{(ROOT / 'backend').as_posix()}:/app:ro",
                          "-w", "/app", "-e", "PYTHONDONTWRITEBYTECODE", BACKEND_IMAGE, "python", "-", app_url,
                          mlflow_url, stdin=APP_EXERCISE, env=run_env, check_ok=False)  # fmt: skip
        if exercise.returncode != 0:
            check("application exercise ran", False, exercise.stderr.strip()[-300:])
        else:
            for name, ok in json.loads(exercise.stdout.strip().splitlines()[-1]).items():
                check(f"ada_app: {name.replace('_', ' ')}", bool(ok))

        print("5. Roles, databases, rights and settings")
        roles = psql(container, "SELECT rolname || ':' || CASE WHEN rolsuper OR rolcreatedb OR "
                     "rolcreaterole OR rolbypassrls OR rolreplication THEN 'privileged' ELSE 'plain' END "
                     "|| ':' || rolconnlimit FROM pg_roles WHERE rolname LIKE 'ada\\_%' AND "
                     "rolname <> 'ada_admin' ORDER BY 1")  # fmt: skip
        check("three login roles without superuser, createdb, createrole, replication or bypassrls",
              roles.splitlines() == ["ada_app:plain:20", "ada_migrator:plain:5", "ada_mlflow:plain:10"],
              " ".join(roles.splitlines()))
        databases = psql(container, "SELECT string_agg(datname, ',' ORDER BY datname) FROM pg_database "
                         "WHERE NOT datistemplate")  # fmt: skip
        check("no test database", databases == "ada,mlflow,postgres", databases)
        rights = psql(container, "SELECT has_database_privilege('public', 'ada', 'CONNECT'), "
                      "has_database_privilege('ada_mlflow', 'ada', 'CONNECT'), "
                      "has_database_privilege('ada_app', 'mlflow', 'CONNECT'), "
                      "has_schema_privilege('ada_app', 'public', 'CREATE')", "ada")  # fmt: skip
        check("PUBLIC, MLflow and the app reach only their own database; the app cannot create",
              rights == "f|f|f|f", rights)
        settings = psql(container, "SELECT string_agg(name || '=' || setting, ',' ORDER BY name) FROM "
                        "pg_settings WHERE name IN ('fsync', 'synchronous_commit', 'full_page_writes', "
                        "'data_checksums', 'max_connections', 'wal_level')")  # fmt: skip
        check("durability on, checksums on, 40 connections",
              settings == "data_checksums=on,fsync=on,full_page_writes=on,max_connections=40,"
              "synchronous_commit=on,wal_level=replica", settings)  # fmt: skip
        mlflow_own = docker("exec", "-e", "PGPASSWORD", container, "psql", "-h", "127.0.0.1", "-U",
                            "ada_mlflow", "-d", "mlflow", "-v", "ON_ERROR_STOP=1", "-c",
                            "CREATE TABLE t (x int); DROP TABLE t;",
                            env={"PGPASSWORD": passwords["ADA_MLFLOW_PASSWORD"]}, check_ok=False)  # fmt: skip
        check("ada_mlflow manages its own database", mlflow_own.returncode == 0,
              mlflow_own.stderr.strip()[-160:])
        marker = psql(container, MARKER_QUERY)
        check("the init script left the completion marker bootstrap.sh waits for",
              INIT_MARKER is not None and marker == INIT_MARKER.group(1), marker)
        code, report = setup_check(container)
        check("check-setup.sql reports nothing on the cluster as set up", code == 0 and report == "", report)
        for database, wrong, right, expected in MISCONFIGURATIONS:
            change(container, database, wrong)
            try:
                code, report = setup_check(container)
            finally:
                change(container, database, right)
            stopped = expected.endswith("does not exist")
            check(f"check-setup.sql reports: {wrong}", expected in report and (code == 3 if stopped else code == 0),
                  f"exit {code}: {report.replace(chr(10), ' | ')[-200:]}")  # fmt: skip
        code, report = setup_check(container)
        check("check-setup.sql reports nothing once every change is put back", code == 0 and report == "", report)
        init_server_race(network, passwords)

        print("6. Representative data in every table")
        filled = docker("run", "--rm", "-i", "--network", network, "-v", f"{(ROOT / 'backend').as_posix()}:/app:ro",
                        "-w", "/app", "-e", "PYTHONDONTWRITEBYTECODE", BACKEND_IMAGE, "python", "-", app_url,
                        stdin=APP_DATA, env=run_env, check_ok=False)  # fmt: skip
        check("application data written as ada_app", filled.returncode == 0, filled.stderr.strip()[-300:])
        mlflow_store = f"postgresql+psycopg://ada_mlflow:{passwords['ADA_MLFLOW_PASSWORD']}@{host}/mlflow"
        tracked = docker("run", "--rm", "-i", "--network", network, "-w", "/tmp", BACKEND_IMAGE, "python", "-",
                         mlflow_store, stdin=MLFLOW_DATA, check_ok=False)  # fmt: skip
        check("MLflow's schema and runs written as ada_mlflow", tracked.returncode == 0,
              tracked.stderr.strip()[-300:])  # fmt: skip
        app_tables = fingerprints(container, "ada")
        mlflow_tables = fingerprints(container, "mlflow")
        rows = {line.split(":")[0]: int(line.split(":")[1]) for line in app_tables}
        check("every application table has rows", all(rows.values()) and len(rows) == 6,
              " ".join(f"{t}={n}" for t, n in rows.items()))  # fmt: skip
        check("MLflow's tables hold the runs", sum(int(line.split(":")[1]) for line in mlflow_tables) > 50,
              f"{len(mlflow_tables)} tables")  # fmt: skip

        print("7. Backup, restore drill, restore, failures, retention")
        backup = docker("exec", container, "sh", "/scripts/backup.sh", "/tmp/backups", check_ok=False)
        check("backup.sh wrote checked backups", backup.returncode == 0 and backup.stdout.count("backup ") == 2,
              backup.stderr.strip()[-200:])  # fmt: skip
        files = docker("exec", container, "sh", "-c", "cd /tmp/backups && ls").stdout.split()
        names = sorted(f.removesuffix(".sha256") for f in files if f.endswith(".sha256"))
        check("each backup is a dump, a manifest and checksums",
              len(names) == 2 and all(f"{n}.{x}" in files for n in names for x in ("dump", "manifest")),
              " ".join(files))  # fmt: skip
        app_backup = next(n for n in names if n.startswith("ada-"))
        mlflow_backup = next(n for n in names if n.startswith("mlflow-"))
        manifest = docker("exec", container, "cat", f"/tmp/backups/{app_backup}.manifest").stdout
        counted = {line.split("\t")[0].removeprefix("public."): int(line.split("\t")[1])
                   for line in manifest.splitlines()}  # fmt: skip
        check("the manifest has the row count of every table", counted == rows, " ".join(manifest.split()))
        twice = docker("exec", container, "sh", "-c", "sh /scripts/backup.sh /tmp/twice > /dev/null && "
                       "sh /scripts/backup.sh /tmp/twice > /dev/null && cd /tmp/twice && ls *.sha256 && "
                       'for s in *.sha256; do sha256sum -c "$s" > /dev/null || exit 1; done', check_ok=False)  # fmt: skip
        check("two backups in a row never share a name", twice.returncode == 0
              and len(set(twice.stdout.split())) == 4, " ".join(twice.stdout.split()))  # fmt: skip
        locked = docker("exec", container, "sh", "-c", "mkdir -p /tmp/locked && "
                        "( flock -n 9 && sleep 4 ) 9> /tmp/locked/.backup.lock > /dev/null 2>&1 & sleep 1; "
                        'sh /scripts/backup.sh /tmp/locked; echo "exit=$?"; ls /tmp/locked', check_ok=False)  # fmt: skip
        check("a backup refuses while another one runs in the folder", locked.stdout.split() == ["exit=1"]
              and "another backup is running" in locked.stderr, (locked.stdout + locked.stderr).strip()[-200:])  # fmt: skip

        drill = Path(tempfile.mkdtemp(prefix="ada-backups-"))
        try:
            docker("cp", f"{container}:/tmp/backups/.", str(drill))
            for name in (app_backup, mlflow_backup):
                verified = docker("run", "--rm", "--user", "postgres", "-v", f"{drill.as_posix()}:/backups",
                                  "-v", f"{POSTGRES.as_posix()}:/scripts:ro", POSTGRES_IMAGE, "sh",
                                  "/scripts/verify-backup.sh", f"/backups/{name}", check_ok=False)  # fmt: skip
                check(f"restore drill in a throwaway server: {name.split('-')[0]}",
                      verified.returncode == 0 and (drill / f"{name}.verified").exists(),
                      (verified.stdout + verified.stderr).strip()[-200:])  # fmt: skip
                marker = drill / f"{name}.verified"
                sums = hashlib.sha256((drill / f"{name}.sha256").read_bytes()).hexdigest()
                check(f"the drill's marker names the files it verified: {name.split('-')[0]}",
                      marker.exists() and marker.read_text().split()[0] == sums)  # fmt: skip
            docker("cp", str(drill / f"{mlflow_backup}.verified"), f"{container}:/tmp/backups/")
            dump = drill / f"{app_backup}.dump"
            dump.write_bytes(dump.read_bytes()[: dump.stat().st_size // 2])  # tampered: the checksum fails
            (drill / f"{app_backup}.verified").unlink()
            rejected = docker("run", "--rm", "--user", "postgres", "-v", f"{drill.as_posix()}:/backups",
                              "-v", f"{POSTGRES.as_posix()}:/scripts:ro", POSTGRES_IMAGE, "sh",
                              "/scripts/verify-backup.sh", f"/backups/{app_backup}", check_ok=False)  # fmt: skip
            check("the drill rejects a tampered backup", rejected.returncode == 1
                  and "checksums" in rejected.stderr and not (drill / f"{app_backup}.verified").exists())  # fmt: skip
        finally:
            shutil.rmtree(drill, ignore_errors=True)

        # The app backup's marker is stale (not the files'); the MLflow one's came from the drill.
        docker("exec", container, "sh", "-c", f"echo 0000 2026-01-01 > /tmp/backups/{app_backup}.verified")
        reported = {"app": "does not match this backup's files: ignored", "mlflow": "passed verify-backup.sh"}
        for name, kind, target, source in ((app_backup, "app", "ada_restored", "ada"),
                                           (mlflow_backup, "mlflow", "mlflow_restored", "mlflow")):  # fmt: skip
            restored = docker("exec", container, "sh", "/scripts/restore.sh", f"/tmp/backups/{name}.dump",
                              target, kind, check_ok=False)  # fmt: skip
            check(f"restore.sh into a new database: {kind}", restored.returncode == 0,
                  (restored.stdout + restored.stderr).strip()[-200:])  # fmt: skip
            check(f"restore.sh reports the verification: {kind}", reported[kind] in restored.stdout + restored.stderr)
            same = fingerprints(container, target) == fingerprints(container, source)
            check(f"every table restored with the same rows and content: {kind}", same)
        check("privileges restored exactly as backed up (schema, tables, defaults)",
              psql(container, PRIVILEGES, "ada_restored") == psql(container, PRIVILEGES, "ada"),
              psql(container, PRIVILEGES, "ada_restored").replace(chr(10), " ")[-300:])  # fmt: skip
        app_on_restore = as_role(container, "ada_app", passwords["ADA_APP_PASSWORD"], "ada_restored",
                                 "SELECT count(*) FROM users")  # fmt: skip
        check("ada_app can use the restored database", app_on_restore.returncode == 0,
              app_on_restore.stderr.strip()[-160:])
        version_write = as_role(container, "ada_app", passwords["ADA_APP_PASSWORD"], "ada_restored",
                                "UPDATE alembic_version SET version_num = 'x'")  # fmt: skip
        check("the restored copy keeps the migration version read-only for ada_app",
              version_write.returncode != 0 and "permission denied" in version_write.stderr)
        again = docker("exec", container, "sh", "/scripts/restore.sh", f"/tmp/backups/{app_backup}.dump",
                       "ada", "app", check_ok=False)  # fmt: skip
        check("restore.sh refuses an existing database", again.returncode == 1 and "refuses" in again.stderr)

        # A dump without its checksums and manifest (an older backup.sh, or a copied file):
        # refused unless asked for; then restored unchecked (here cut short: pg_restore fails).
        docker("exec", container, "sh", "-c", f"mkdir -p /tmp/broken && head -c 20000 "
               f"/tmp/backups/{app_backup}.dump > /tmp/broken/ada-cut.dump")  # fmt: skip
        legacy = docker("exec", container, "sh", "/scripts/restore.sh", "/tmp/broken/ada-cut.dump",
                        "ada_legacy", "app", check_ok=False)  # fmt: skip
        legacy_db = psql(container, "SELECT count(*) FROM pg_database WHERE datname = 'ada_legacy'")
        check("a backup without checksums and manifest is refused unless asked for",
              legacy.returncode == 1 and "--allow-unverified" in legacy.stderr and legacy_db == "0",
              legacy.stderr.strip()[-200:])  # fmt: skip
        docker("exec", container, "sh", "-c", f"mkdir -p /tmp/partial && cp /tmp/backups/{app_backup}.dump "
               f"/tmp/backups/{app_backup}.manifest /tmp/partial/ && grep '[.]dump$' "
               f"/tmp/backups/{app_backup}.sha256 > /tmp/partial/{app_backup}.sha256")  # fmt: skip
        partial = docker("exec", container, "sh", "/scripts/restore.sh", f"/tmp/partial/{app_backup}.dump",
                         "ada_partial", "app", check_ok=False)  # fmt: skip
        partial_db = psql(container, "SELECT count(*) FROM pg_database WHERE datname = 'ada_partial'")
        check("checksums that leave the manifest out are refused", partial.returncode == 1
              and "does not list exactly" in partial.stderr and partial_db == "0", partial.stderr.strip()[-200:])  # fmt: skip
        broken = docker("exec", container, "sh", "/scripts/restore.sh", "--allow-unverified",
                        "/tmp/broken/ada-cut.dump", "ada_broken", "app", check_ok=False)  # fmt: skip
        check("a failed restore says so", broken.returncode == 1 and "nothing was restored" in broken.stderr,
              broken.stderr.strip()[-200:])  # fmt: skip
        closed = as_role(container, "ada_app", passwords["ADA_APP_PASSWORD"], "ada_broken", "SELECT 1")
        check("ada_app cannot connect to the failed restore", closed.returncode != 0
              and "permission denied" in closed.stderr, closed.stderr.strip()[-160:])  # fmt: skip
        owner_closed = as_role(container, "ada_migrator", passwords["ADA_MIGRATOR_PASSWORD"], "ada_broken",
                               "SELECT 1")  # fmt: skip
        check("nor can its owner", owner_closed.returncode != 0 and "permission denied" in owner_closed.stderr)
        empty = psql(container, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'", "ada_broken")
        check("the failed restore left no partial data", empty == "0", f"{empty} tables")
        # A dump whose checksums no longer match: refused before anything is created.
        docker("exec", container, "sh", "-c", f"cp /tmp/backups/{app_backup}.sha256 /tmp/backups/{app_backup}"
               f".manifest /tmp/broken/ && cp /tmp/broken/ada-cut.dump /tmp/broken/{app_backup}.dump")  # fmt: skip
        tampered = docker("exec", container, "sh", "/scripts/restore.sh", f"/tmp/broken/{app_backup}.dump",
                          "ada_tampered", "app", check_ok=False)  # fmt: skip
        exists = psql(container, "SELECT count(*) FROM pg_database WHERE datname = 'ada_tampered'")
        check("a tampered backup is refused before a database is created",
              tampered.returncode == 1 and "checksums" in tampered.stderr and exists == "0")  # fmt: skip

        # Retention: four old complete backups, three named by an older backup.sh, and today's.
        # The oldest has a marker that matches its files; the third one's is stale. Kept: the
        # newest two (BACKUP_KEEP_MIN=2) and the newest verified one, however old.
        old = ["20260101T000000Z", "20260201T000000Z-0a1b2c", "20260301T000000Z", "20260401T000000Z"]
        fake = " && ".join(f"for x in dump manifest sha256; do touch -d '2026-0{i + 1}-01 00:00:00' "
                           f"/tmp/retention/ada-{stamp}.$x; done" for i, stamp in enumerate(old))  # fmt: skip
        docker("exec", container, "sh", "-c", f"mkdir -p /tmp/retention && {fake} && cd /tmp/retention && "
               f"echo \"$(sha256sum < ada-{old[0]}.sha256 | cut -d ' ' -f 1) 2026-01-01\" > ada-{old[0]}.verified && "
               f"echo '0000 2026-03-01' > ada-{old[2]}.verified")  # fmt: skip
        pruned = docker("exec", "-e", "BACKUP_KEEP_DAYS=1", "-e", "BACKUP_KEEP_MIN=2", container, "sh",
                        "/scripts/backup.sh", "/tmp/retention", check_ok=False)  # fmt: skip
        kept = sorted(f.removesuffix(".sha256") for f in docker("exec", container, "ls", "/tmp/retention")
                      .stdout.split() if f.startswith("ada-") and f.endswith(".sha256"))  # fmt: skip
        newest = [n for n in kept if n not in {f"ada-{stamp}" for stamp in old}]
        check("retention keeps the newest two and the newest verified backup, not a stale marker's",
              pruned.returncode == 0 and kept == sorted([f"ada-{old[0]}", f"ada-{old[3]}", *newest])
              and len(newest) == 1 and f"ada-{old[2]}.verified does not match" in pruned.stderr,
              " ".join(kept) + " " + pruned.stderr.strip()[-160:])  # fmt: skip
    except RuntimeError as exc:
        print(f"could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        docker("rm", "-f", container, check_ok=False)  # its own container; the data was in memory
        docker("network", "rm", network, check_ok=False)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\nRESULT: {'ALL CHECKS PASSED' if not failed else f'{len(failed)} FAILED: {failed}'}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
