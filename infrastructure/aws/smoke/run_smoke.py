"""Local smoke of the production stack: the release's own images, bundle and compose file.

Standard library only (Python 3.10+); Docker on the host. Run from the repository root:

    python infrastructure/aws/smoke/run_smoke.py --out .benchmark-out/production-smoke-<n>
        [--skip-build] [--skip-heavy] [--skip-calibration] [--keep]

1. builds the four images of a release (backend, frontend, MLflow, host bundle) under a local
   tag, unpacks the host bundle like ada-install-bundle does, and writes throwaway settings
   and secrets (random, never printed) for this run only;
2. starts compose.production.yml with compose.smoke.yml (an S3 emulator, local logging, tmpfs
   data: no Docker volume is created) as project "ada-smoke", next to the development stack,
   with APP_ENV=production: the database checked as bootstrap.sh checks it (healthy is the final
   server, the completion marker, check-setup.sql), the migrations as ada_migrator, the API as
   ada_app, MLflow as ada_mlflow, Redis with a password;
3. checks what verify.sh checks, plus the hardening (read-only root, dropped capabilities,
   no-new-privileges, loopback-only ports, the internal data network);
4. runs the API smokes and the browser smoke against it, then the largest workloads,
   recording each heavy step's answer size (``isolated_answer_received``), and the acceptance
   run's combined maximum (that its steps work together; the laptop says nothing about 4 GiB);
5. calibrates the optional child memory limits (D11): the largest upload and query with
   decreasing limits, recording which pass;
6. backs up as ada-backup.sh does on the instance, with its users, in a folder of the Docker
   host's own file system (Linux modes): prepare-backups, backup.sh as postgres, the restore
   drill as postgres, backup_to_s3.py as uid 10001 with group 70, again (an object is never
   replaced), and restore.sh as postgres into a new database;
7. stops and removes the project's containers and networks (``--keep`` leaves them running),
   and empties the backups folder.

Nothing here touches AWS, the development stack or any existing volume. Results:
<out>/report.json. Exit 0 when every check passed.
"""

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import memory_benchmark as mb  # noqa: E402

TAG = "sha-" + "0" * 40
REGISTRY = "ada-local"
PROJECT = "ada-smoke"
BASE = "http://127.0.0.1:18080"
API = "http://127.0.0.1:18000"
SMOKE_OVERRIDE = ROOT / "infrastructure" / "aws" / "smoke" / "compose.smoke.yml"
IMAGES = {
    "backend": (["--target", "runtime", str(ROOT / "backend")]),
    "frontend": ([str(ROOT / "frontend")]),
    "mlflow": ([str(ROOT / "infrastructure" / "docker" / "mlflow")]),
    "host": (["-f", str(ROOT / "infrastructure" / "aws" / "host-bundle.Dockerfile"), str(ROOT)]),
}  # fmt: skip
results: list[dict[str, Any]] = []


DIGESTS: dict[str, str] = {}  # kind -> sha256:..., when the images come from the registry


def image(kind: str) -> str:
    """The reference compose runs: by digest when the release's digests are known (as on the
    instance: ada-install-bundle), else the local build's tag."""
    reference = f"{REGISTRY}/ai-data-analyst-{kind}:{TAG}"
    return f"{reference}@{DIGESTS[kind]}" if kind in DIGESTS else reference


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def check(name: str, ok: bool, detail: Any = "") -> bool:
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' - ' + str(detail) if detail != '' else ''}", flush=True)
    return bool(ok)


def docker(*args: str, check_ok: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env={**os.environ, "MSYS_NO_PATHCONV": "1", **(env or {})})  # fmt: skip
    if check_ok and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])} failed: {result.stderr.strip()[-800:]}")
    return result


class Stack:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.release = out / "release" / TAG
        self.run_dir = out / "run"
        # The backups on the Docker host's own file system (Linux modes, as on the instance; a
        # Windows folder would not show them): created by Docker as a new volume is (root, 0755).
        self.backups = f"/tmp/ada-smoke-backups-{secrets.token_hex(4)}"
        self.extra: list[Path] = []

    def compose(self, *args: str, check_ok: bool = True) -> subprocess.CompletedProcess[str]:
        files = ["-f", str(self.release / "compose.production.yml"), "-f", str(SMOKE_OVERRIDE)]
        for extra in self.extra:
            files += ["-f", str(extra)]
        return docker("compose", "-p", PROJECT, *files, "--env-file", str(self.run_dir / "config.env"),
                      "--env-file", str(self.release / "release.env"), *args, check_ok=check_ok)  # fmt: skip

    def unpack(self) -> None:
        self.release.mkdir(parents=True)
        cid = docker("create", image("host"), "x").stdout.strip()
        try:
            docker("cp", f"{cid}:/bundle/.", str(self.release))
        finally:
            docker("rm", cid)
        settings = (self.release / "env" / "acceptance.env").as_posix()
        (self.release / "release.env").write_text(
            f"ADA_IMAGE_TAG={TAG}\nADA_SETTINGS_FILE={settings}\nADA_BACKEND_IMAGE={image('backend')}\n"
            f"ADA_FRONTEND_IMAGE={image('frontend')}\nADA_MLFLOW_IMAGE={image('mlflow')}\n")

    def write_secrets(self) -> None:
        """Throwaway values for this run only (random; never printed; under --out)."""
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "aws").mkdir()
        value = {name: secrets.token_hex(24) for name in
                 ("postgres", "migrator", "app", "mlflow", "jwt", "redis", "s3_key", "s3_secret")}  # fmt: skip
        files = {
            "config.env": f"ADA_ENVIRONMENT=smoke\nADA_AWS_REGION=eu-central-1\nAWS_REGION=eu-central-1\n"
                          f"AWS_DEFAULT_REGION=eu-central-1\nADA_APP_BUCKET=ada-smoke-app\n"
                          f"AWS_S3_BUCKET=ada-smoke-app\nADA_BACKUP_BUCKET=ada-smoke-backups\n"
                          f"ADA_LOG_GROUP=/ada/smoke/containers\nADA_REGISTRY={REGISTRY}\n"
                          f"ADA_RUN_DIR={self.run_dir.as_posix()}\nADA_SMOKE_DIR={self.out.as_posix()}\n"
                          f"ADA_SMOKE_BACKUPS={self.backups}\n",
            "app.env": f"DATABASE_URL=postgresql+psycopg://ada_app:{value['app']}@postgres:5432/ada\n"
                       f"JWT_SECRET={value['jwt']}\nCELERY_BROKER_URL=redis://:{value['redis']}@redis:6379/0\n",
            "migrate.env": f"MIGRATION_DATABASE_URL=postgresql+psycopg://ada_migrator:{value['migrator']}"
                           f"@postgres:5432/ada\n",
            "postgres.env": f"POSTGRES_PASSWORD={value['postgres']}\nADA_MIGRATOR_PASSWORD={value['migrator']}\n"
                            f"ADA_APP_PASSWORD={value['app']}\nADA_MLFLOW_PASSWORD={value['mlflow']}\n",
            "mlflow.env": f"MLFLOW_BACKEND_STORE_URI=postgresql://ada_mlflow:{value['mlflow']}"
                          f"@postgres:5432/mlflow\n",
            "redis.conf": f"requirepass {value['redis']}\n",
            "llm.env": "# no language-model key: the settings file's offline demo model\n",
            "s3.env": f"AWS_ACCESS_KEY_ID={value['s3_key']}\nAWS_SECRET_ACCESS_KEY={value['s3_secret']}\n",
            "aws/credentials": f"[default]\naws_access_key_id = {value['s3_key']}\n"
                               f"aws_secret_access_key = {value['s3_secret']}\n",
            "aws/config": "[default]\nregion = eu-central-1\ns3 =\n    addressing_style = path\n",
        }  # fmt: skip
        for name, text in files.items():
            (self.run_dir / name).write_text(text, encoding="utf-8", newline="\n")


def http(url: str, timeout: float = 10) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def wait_http(url: str, status: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if http(url) == status:
            return True
        time.sleep(2)
    return http(url) == status


def answer_sizes(stack: Stack) -> dict[str, int]:
    """The largest heavy-step answer (bytes) per request id, from the API's own log lines."""
    text = stack.compose("logs", "--no-color", "--no-log-prefix", "api", "worker", check_ok=False).stdout
    sizes: dict[str, int] = {}
    for line in text.splitlines():
        if line.startswith("{") and "isolated_answer_received" in line:
            try:
                record = json.loads(line)
                key = record.get("request_id") or record.get("job_id") or ""
                sizes[key] = max(sizes.get(key, 0), int(record["answer_bytes"]))
            except (json.JSONDecodeError, KeyError, ValueError):
                pass
    return sizes


def checks(stack: Stack) -> None:
    say("checks: health, readiness, hardening")
    ps = {}
    for line in stack.compose("ps", "--format", "{{.Service}} {{.State}} {{.Health}}").stdout.splitlines():
        service, *state = line.split()
        ps[service] = " ".join(state)
    for service in ("postgres", "redis", "mlflow", "api", "worker", "frontend"):
        check(f"{service} running and healthy", ps.get(service) == "running healthy", ps.get(service))
    check("API ready (database, storage)", wait_http(f"{API}/ready", 200, 60))
    check("frontend serves the app", http(f"{BASE}/") == 200)
    check("frontend proxies the API (anonymous /auth/me is 401)", http(f"{BASE}/api/v1/auth/me") == 401)
    check("API documentation off in production", http(f"{API}/docs") == 404)
    health = stack.compose("exec", "-T", "mlflow", "python", "-c",
                           "import urllib.request as u; print(u.urlopen('http://127.0.0.1:5000/health', timeout=5).status)",
                           check_ok=False)  # fmt: skip
    check("MLflow answers", health.returncode == 0 and health.stdout.strip() == "200")
    status = stack.compose("exec", "-T", "api", "python", "-m", "app.core.admission_status", "status",
                           check_ok=False)  # fmt: skip
    state = json.loads(status.stdout.strip().splitlines()[-1]) if status.returncode == 0 else {}
    check("admission state readable, drained", state.get("drained") is True, state.get("kinds"))
    for service in ("api", "worker", "frontend"):
        cid = stack.compose("ps", "-q", service).stdout.strip()
        info = json.loads(docker("inspect", cid).stdout)[0]["HostConfig"]
        check(f"{service}: read-only root, all capabilities dropped, no-new-privileges",
              info["ReadonlyRootfs"] and info["CapDrop"] == ["ALL"]
              and "no-new-privileges:true" in (info["SecurityOpt"] or []))  # fmt: skip
        bindings = [b["HostIp"] for ports in (info["PortBindings"] or {}).values() for b in ports]
        check(f"{service}: published on 127.0.0.1 only", all(ip == "127.0.0.1" for ip in bindings), bindings)
    writable = stack.compose("exec", "-T", "api", "sh", "-c", "touch /app/x", check_ok=False)
    check("api cannot write its image's files", writable.returncode != 0)
    data = json.loads(docker("network", "inspect", f"{PROJECT}_data").stdout)[0]
    members = sorted(c["Name"].split("-")[2] for c in data["Containers"].values())
    check("data network is internal", data["Internal"] is True, members)
    for service in ("postgres", "redis"):
        cid = stack.compose("ps", "-q", service).stdout.strip()
        networks = json.loads(docker("inspect", cid).stdout)[0]["NetworkSettings"]["Networks"]
        check(f"{service} only on the internal data network", list(networks) == [f"{PROJECT}_data"], list(networks))
    pg_ok = stack.compose("exec", "-T", "postgres", "psql", "-U", "ada_admin", "-d", "ada", "-tAc",
                          "SELECT has_schema_privilege('ada_app', 'public', 'CREATE')", check_ok=False)  # fmt: skip
    check("ada_app cannot create in the schema", pg_ok.stdout.strip() == "f", pg_ok.stdout.strip())


def smokes(stack: Stack) -> None:
    say("API smokes and the browser smoke")
    for script in ("smoke_agent_workflow.py", "smoke_ml_workflow.py", "smoke_jobs.py"):
        ok, detail, _ = mb.smoke(script)
        check(f"API smoke: {script}", ok, detail)
    ok, detail, _ = mb.browser(stack.out)
    check("browser smoke (Playwright, production images)", ok, detail)


def heavy(stack: Stack, inputs: Path) -> dict[str, Any]:
    """The largest inputs, each step under its own request id so its answer size is its own."""
    say("largest workloads, with answer sizes")
    work = mb.Heavy(inputs)
    ok, detail, _ = work.setup()
    check("heavy: setup", ok, detail)
    ids: dict[str, str] = {}
    datasets: dict[str, str] = {}
    for name, path in (("upload max.csv", inputs / "max.csv"), ("upload max.xlsx", inputs / "max.xlsx"),
                       ("upload of the mixed-type spreadsheet at the limit",
                        mb.make_mixed_xlsx(inputs / "mixed_max_480mib.xlsx")),
                       ("upload max_ml.csv", inputs / "max_ml.csv")):  # fmt: skip
        ids[name] = f"smoke-{len(ids)}-{secrets.token_hex(4)}"
        status, body = mb.upload(work.token, path, request_id=ids[name])
        check(f"heavy: {name}", status == 201, f"HTTP {status}")
        if status == 201:
            datasets[path.name] = body["dataset"]["id"]
    work.datasets.update(datasets)
    requests = (("query over max.csv", "max.csv", "query", {"plan": {
                    "group_by": [{"column": "region"}, {"column": "category"}],
                    "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"},
                                     {"function": "count", "alias": "orders"}],
                    "order_by": [{"field": "revenue", "direction": "desc"}]}}, 200),
                ("train 50k x 50", "max_ml.csv", "models", {"plan": {
                    "task_type": "classification", "target_column": "label",
                    "feature_columns": [f"n{i}" for i in range(40)] + [f"t{i}" for i in range(10)]}}, 201))  # fmt: skip
    for name, source, endpoint, body, expected in requests:
        ids[name] = f"smoke-{len(ids)}-{secrets.token_hex(4)}"
        dataset = datasets.get(source)
        status = mb.request("POST", f"/api/v1/datasets/{dataset}/{endpoint}", work.token, body, timeout=600,
                            request_id=ids[name])[0] if dataset else 0  # fmt: skip
        check(f"heavy: {name}", status == expected, f"HTTP {status}")
    logged = answer_sizes(stack)
    sizes = {name: logged.get(request_id) for name, request_id in ids.items()}
    say(f"answer sizes (bytes): {sizes}")
    # The acceptance run's combined maximum, so its code has run before the instance: here it only
    # shows that the steps work together on the production images, not that 4 GiB is enough.
    ok, detail, combined = mb.combined_maximum(work, inputs)
    check("heavy: combined maximum (the harness, not a 4 GiB measurement)", ok, detail)
    return {"answer_bytes": sizes, "datasets": work.datasets, "token": work.token, **combined}


def calibrate(stack: Stack, inputs: Path) -> dict[str, Any]:
    """The largest upload and query under decreasing child limits (D11): which pass."""
    say("calibration of the optional child memory limits")
    found: dict[str, Any] = {"upload_mixed_spreadsheet": {}, "query_max.csv": {}}
    work = mb.Heavy(inputs)
    work.token = mb.account("calibration")
    ok, detail, _ = work.upload_max("max.csv")  # with the release's settings: the query's data
    if not ok:
        return {"error": f"max.csv upload: {detail}"}
    spreadsheet = mb.make_mixed_xlsx(inputs / "mixed_max_480mib.xlsx")
    override = stack.run_dir / "calibration.yml"
    stack.extra = [override]
    try:
        for upload_mb, query_mb in ((1024, 512), (768, 384), (640, 256), (512, 192)):
            override.write_text(f"services:\n  api:\n    environment:\n      UPLOAD_MAX_MEMORY_MB: \"{upload_mb}\"\n"
                                f"      QUERY_MAX_MEMORY_MB: \"{query_mb}\"\n")  # fmt: skip
            stack.compose("up", "-d", "--wait", "--no-deps", "api")
            status, body = mb.upload(work.token, spreadsheet)
            code = (body or {}).get("error", {}).get("code")
            found["upload_mixed_spreadsheet"][upload_mb] = "pass" if status == 201 else f"HTTP {status} {code}"
            ok, detail, _ = work.query_max()
            found["query_max.csv"][query_mb] = "pass" if ok else detail[:80]
            say(f"  upload {upload_mb} MiB / query {query_mb} MiB: {found}")
    finally:
        stack.extra = []
        stack.compose("up", "-d", "--wait", "--no-deps", "api")  # back to the release's settings
    return found


def backups(stack: Stack) -> None:
    """As ada-backup.sh does it on the instance, with the same users: the folder prepared, the
    dump as postgres, the drill as postgres, the upload as uid 10001 with group 70."""
    say("backup, restore drill, upload, upload again, restore")

    def mode(path: str) -> str:
        return stack.compose("exec", "-T", "postgres", "stat", "-c", "%u:%g %a", path, check_ok=False).stdout.strip()

    prepared = stack.compose("--profile", "tools", "run", "--rm", "prepare-backups", check_ok=False)
    check("prepare-backups: the folder is postgres's, 0750", prepared.returncode == 0 and mode("/backups") == "70:70 750",
          mode("/backups") or prepared.stderr.strip()[-200:])  # fmt: skip
    out = stack.compose("exec", "-T", "-u", "postgres", "postgres", "sh", "/scripts/backup.sh", "/backups",
                        check_ok=False)  # fmt: skip
    names = [line.split()[1].rsplit("/", 1)[1].removesuffix(".dump") for line in out.stdout.splitlines()
             if line.startswith("backup /backups/")]  # fmt: skip
    check("backup.sh as postgres: both databases", out.returncode == 0 and len(names) == 2, names or out.stderr[-200:])
    if names:
        check("the backup's files are 70:70 0640", mode(f"/backups/{names[0]}.dump") == "70:70 640",
              mode(f"/backups/{names[0]}.dump"))  # fmt: skip
        again = stack.compose("--profile", "tools", "run", "--rm", "prepare-backups", check_ok=False)
        check("prepare-backups again, with backups there: nothing changes", again.returncode == 0
              and mode(f"/backups/{names[0]}.dump") == "70:70 640", again.stderr.strip()[-200:])  # fmt: skip
    for name in names:
        verified = stack.compose("--profile", "tools", "run", "--rm", "verify", f"/backups/{name}", check_ok=False)
        check(f"restore drill: {name.split('-')[0]}", verified.returncode == 0, verified.stdout.strip()[-120:])
    init = stack.compose("--profile", "tools", "run", "--rm", "-e", "AWS_S3_BUCKET=ada-smoke-backups",
                         "bucket-init", check_ok=False)  # fmt: skip
    check("backup bucket created in the emulator", init.returncode == 0, init.stderr.strip()[-200:])
    args = ["--profile", "tools", "run", "--rm", "backup", "--bucket", "ada-smoke-backups",
            *[f"/backups/{name}" for name in names]]  # fmt: skip
    first = stack.compose(*args, check_ok=False)
    uploaded = first.stdout.count("uploaded s3://")
    check("backup_to_s3.py uploads dump, manifest, checksums and marker",
          first.returncode == 0 and uploaded == 4 * len(names), first.stdout.strip()[-300:])  # fmt: skip
    second = stack.compose(*args, check_ok=False)
    present = second.stdout.count("present s3://")
    check("uploading again replaces nothing (If-None-Match honoured by the emulator)",
          second.returncode == 0 and present == 4 * len(names), second.stdout.strip()[-300:])  # fmt: skip
    app = next((n for n in names if n.startswith("ada-")), None)
    if app:
        restored = stack.compose("exec", "-T", "-u", "postgres", "postgres", "sh", "/scripts/restore.sh",
                                 f"/backups/{app}.dump", "ada_restored", "app", check_ok=False)  # fmt: skip
        check("restore.sh as postgres into a new database", restored.returncode == 0,
              (restored.stdout + restored.stderr).strip().splitlines()[-1:])


def reboot(stack: Stack) -> None:
    """Redis started again on what its first start wrote, as at every boot after the first
    (stack.sh stop, then stack.sh up), with the API and the worker, which need it. Its
    entrypoint, started as root without CAP_DAC_READ_SEARCH, could not enter that start's
    appendonlydir, and every later start failed: the first boot after the first deployment
    found Redis down. PostgreSQL is not stopped: here its data is in tmpfs."""
    say("a reboot: Redis, the API and the worker stopped, then started on Redis's own volume")
    stopped = stack.compose("stop", "api", "worker", "redis", check_ok=False)
    check("reboot: Redis, the API and the worker stop", stopped.returncode == 0, stopped.stderr.strip()[-200:])
    started = stack.compose("up", "-d", "--wait", check_ok=False)
    check("reboot: they start again on Redis's data, every health check passing", started.returncode == 0,
          started.stderr.strip()[-300:])  # fmt: skip
    opened = stack.compose("run", "--rm", "--no-deps", "api", "python", "-m", "app.core.admission_status",
                           "open", "--timeout", "90", check_ok=False)  # fmt: skip
    check("reboot: admissions open again (stack.sh up does the same)", opened.returncode == 0,
          opened.stdout.strip()[-200:])  # fmt: skip
    check("reboot: API ready", wait_http(f"{API}/ready", 200, 60))
    check("reboot: frontend proxies the API", http(f"{BASE}/api/v1/auth/me") == 401)


def database_as_bootstrap_sees_it(stack: Stack) -> None:
    """What bin/bootstrap.sh asks of a new database on the instance, of the bundle's own files,
    right after the stack's PostgreSQL turned healthy: healthy is the final server (the health
    check asks over TCP; the image's init server answers on its socket only), its init script's
    completion marker is there, and check-setup.sql finds it set up as production's."""
    say("the database as the first deployment checks it")
    psql = ("exec", "-T", "postgres", "psql", "-U", "ada_admin", "-d", "postgres", "-qtAX", "-v", "ON_ERROR_STOP=1")
    ready = stack.compose("exec", "-T", "postgres", "sh", "/scripts/wait-final-server.sh", "5", check_ok=False)
    check("healthy is the final PostgreSQL server (wait-final-server.sh at once)", ready.returncode == 0,
          (ready.stdout + ready.stderr).strip()[-200:])  # fmt: skip
    wanted = re.search(r'^INIT_MARKER="(.*)"$', (ROOT / "infrastructure" / "aws" / "bin" / "bootstrap.sh")
                       .read_text(encoding="utf-8"), re.M)  # fmt: skip
    marker = stack.compose(*psql, "-c", "SELECT coalesce(shobj_description((SELECT oid FROM pg_database WHERE "
                           "datname = 'ada'), 'pg_database'), '')", check_ok=False)  # fmt: skip
    check("the init script's completion marker", wanted is not None and marker.stdout.strip() == wanted.group(1),
          marker.stdout.strip()[-120:] or marker.stderr.strip()[-200:])  # fmt: skip
    setup = stack.compose(*psql, "-f", "/scripts/check-setup.sql", check_ok=False)
    check("check-setup.sql: set up as production's", setup.returncode == 0 and not setup.stdout.strip(),
          (setup.stdout + setup.stderr).strip()[-200:])  # fmt: skip


def main() -> int:
    global REGISTRY, TAG
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", required=True)
    parser.add_argument("--inputs", default=str(ROOT / ".benchmark-out" / "inputs"))
    parser.add_argument("--skip-build", action="store_true", help="use images built already")
    parser.add_argument("--registry", default=REGISTRY, help="the images' registry (default: local)")
    parser.add_argument("--tag", default=TAG, help="the images' tag: sha-<40 hex>")
    parser.add_argument("--digests", default="", help="host,backend,frontend,mlflow digests: run the images "
                        "by digest, as the instance does (the deploy workflow, after pulling them by digest)")
    parser.add_argument("--skip-heavy", action="store_true")
    parser.add_argument("--skip-calibration", action="store_true")
    parser.add_argument("--keep", action="store_true", help="leave the stack running")
    args = parser.parse_args()
    REGISTRY, TAG = args.registry, args.tag  # the deploy workflow smokes the images it deploys
    if args.digests:
        DIGESTS.update(zip(("host", "backend", "frontend", "mlflow"), args.digests.split(","), strict=True))
    out = Path(args.out).resolve()
    if out.exists():
        print(f"{out} exists and is kept: choose a new --out", file=sys.stderr)
        return 2
    out.mkdir(parents=True)
    mb.BASE = BASE
    mb.BROWSER_NETWORK = f"{PROJECT}_edge"
    report: dict[str, Any] = {"tag": TAG, "images": {}}
    stack = Stack(out)

    def compose_for_the_benchmark(*args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        """The benchmark's compose(), on this stack (its logs, its settings)."""
        result = stack.compose(*args, check_ok=False)
        if check and result.returncode != 0:
            sys.exit(f"docker compose {' '.join(args)} failed: {result.stderr[-500:]}")
        return result.stdout

    mb.compose = compose_for_the_benchmark
    try:
        if not args.skip_build:
            for kind, build_args in IMAGES.items():
                say(f"building {image(kind)}")
                docker("build", "--tag", image(kind), *build_args)
        for kind in IMAGES:
            report["images"][kind] = docker("image", "inspect", image(kind), "--format", "{{.Id}}").stdout.strip()
        stack.unpack()
        stack.write_secrets()
        say("starting the production stack (project ada-smoke)")
        stack.compose("up", "-d", "--wait", "postgres", "redis", "s3")
        database_as_bootstrap_sees_it(stack)
        stack.compose("--profile", "tools", "run", "--rm", "bucket-init")
        opened = stack.compose("run", "--rm", "--no-deps", "api", "python", "-m", "app.core.admission_status",
                               "open", "--timeout", "90", check_ok=False)  # fmt: skip
        check("admissions opened on the new Redis before anyone asks (deploy.sh does the same)",
              opened.returncode == 0, opened.stdout.strip()[-200:])  # fmt: skip
        migrated = stack.compose("--profile", "tools", "run", "--rm", "migrate", check_ok=False)
        check("migrations as ada_migrator", migrated.returncode == 0, migrated.stderr.strip()[-200:])
        started = stack.compose("up", "-d", "--wait", check_ok=False)
        check("stack up, every health check passing", started.returncode == 0, started.stderr.strip()[-300:])
        checks(stack)
        smokes(stack)
        if not args.skip_heavy:
            report["heavy"] = {k: v for k, v in heavy(stack, Path(args.inputs)).items() if k != "token"}
        if not args.skip_calibration:
            report["calibration"] = calibrate(stack, Path(args.inputs))
        backups(stack)
        reboot(stack)
    except Exception as exc:  # a crashed step is a failed run, not a crashed smoke
        check("smoke ran to the end", False, f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        logs = stack.compose("logs", "--no-color", check_ok=False).stdout if stack.release.exists() else ""
        (out / "stack.log").write_text(logs, encoding="utf-8")
        if not args.keep and stack.release.exists():
            stack.compose("--profile", "tools", "down", "--remove-orphans", check_ok=False)
            docker("volume", "rm", f"{PROJECT}_redis-data", check_ok=False)  # the run's only volume
            # The run's backups folder on the Docker host: its contents go with the run.
            docker("run", "--rm", "--network", "none", "-v", f"{stack.backups}:/backups", "--entrypoint", "sh",
                   "postgres:17-alpine@sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24",
                   "-c", "rm -rf /backups/* /backups/.backup.lock", check_ok=False)  # fmt: skip
    report["checks"] = results
    report["passed"] = all(r["ok"] for r in results)
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    failed = [r["check"] for r in results if not r["ok"]]
    print(f"\nRESULT: {'ALL CHECKS PASSED' if not failed else f'{len(failed)} FAILED: {failed}'}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
