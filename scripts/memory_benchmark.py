"""Memory and capacity benchmark of the production-like stack (no API key, fake model only).

Standard library only (Python 3.10+); runs on the host with Docker. The stack is
infrastructure/docker/compose.prodlike.yml: runtime images, the small-server settings and
two CPUs, separate from the development stack.

    python scripts/memory_benchmark.py up [--enforce]   # credentials file, images, stack
    python scripts/memory_benchmark.py run --out .benchmark-out/<new name> [--idle-seconds 300]
        [--browser] [--skip-heavy] [--budget-mib 1536 --idle-budget-mib 1229 --swap-budget-mib 512]
    python scripts/memory_benchmark.py stop             # containers stop; volumes are kept
    python scripts/memory_benchmark.py recheck --out .benchmark-out/<run>  # reads only

`up` writes throwaway credentials for this local stack to infrastructure/docker/.env.prodlike
(git-ignored, never printed) the first time. `--enforce` replaces the generous per-container
ceilings with limits that add up to the 1.5 GiB budget, plus a little swap.

`run` reads, once a second, every application container's cgroup counters (process memory,
file cache, swap, out-of-memory kills) and the Docker VM's memory, and every 5 seconds each
container's processes (from the host's process table): all from a separate, read-only sampler
container, so nothing runs inside the measured containers. It drives the workloads through
the web server as a browser does (the largest allowed inputs and adversarial spreadsheets
included), probes /health, and writes samples.jsonl, phases.json, report.json and report.md
with the tested configuration (images, limits, CPUs, non-secret settings, file hashes) and
/health latency per phase. It refuses an --out folder that already holds results. The S3
emulator is reported apart: on AWS it is S3, not part of the server. The "VM" figures are the
Docker Desktop VM of the machine the benchmark runs on, not the target server.

Under concurrency every operation's time is split from the API and worker logs: end to end
(as the client saw it), waiting in the broker's queue (jobs), waiting for an admission slot,
and active work (the rest).

`recheck` recomputes the integrity checks below from a finished run's files and prints them;
it writes nothing, so earlier runs keep their reports and verdicts.

Acceptance criteria (defaults: a 2 GiB server, about 0.5 GiB of it for the OS):
  P0 the telemetry is complete: every container sampled, no gap over 5 s, VM and processes;
     and sound: the same containers at the end as at the start, no sample reading no
     memory, API and worker memory that moves, the connection probe answering, admission
     telemetry for every timed operation and no negative active time
  P1 every workload passes          P2 no out-of-memory kill, no container restart
  P3 idle <= 1.2 GiB                P4 light workloads <= 1.5 GiB, no swap
  P5 heavy workloads <= 1.5 GiB and <= 512 MiB swap; under concurrency, each operation's
     execution time <= 2x its time alone (waiting in the queue is reported, not judged)
  P6 /health p95 < 500 ms
  P7 every MLflow run this benchmark created is finished, with params, metrics and the model
Memory is the containers' process memory (anon + shmem); the working set (usage minus
inactive file cache, as `docker stats` shows) is reported next to it.

Exit code: 0 = every criterion passed, 1 = a criterion failed, 2 = the benchmark could not run
or its telemetry is incomplete (the measurement itself is then not trustworthy).
"""

import argparse
import json
import os
import random
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "infrastructure" / "docker" / "compose.prodlike.yml"
ENV_FILE = ROOT / "infrastructure" / "docker" / ".env.prodlike"
PROJECT = "ai-data-analyst-prodlike"
BASE = "http://127.0.0.1:8090"  # the web server, as a browser reaches it
API_PROBE = "http://127.0.0.1:8091"  # the API directly, for the /health latency probe
BROWSER_NETWORK: str | None = None  # the network the frontend is on; default: <project>_default
# Read at each call, so another stack (scripts/acceptance.py) can set them first.
SAMPLER_CPUSET: str | None = "4"  # the sampler's own CPU, away from the measured two
PG_USER = "ada"  # the connection probe's PostgreSQL user (the production superuser: ada_admin)
REDIS_CLI = ["redis-cli"]  # how to run redis-cli in the redis container (a password: a wrapper)
SAMPLER_IMAGE = "ai-data-analyst-backend:prodlike"
SAMPLE_DATA = ROOT / "sample_data"
APP_SERVICES = ["api", "worker", "mlflow", "postgres", "redis", "frontend"]
OUTSIDE_BUDGET = ["s3"]  # AWS S3 on a real server
MIB = 1024 * 1024
# The host's counters in every VM sample (the sampler records null for one it cannot read).
HOST_COUNTERS = ("total", "available", "swap_total", "swap_free", "swap_in_pages", "swap_out_pages")
# Defaults of the criteria (MiB): a 2 GiB server, about 0.5 GiB of it for the OS (run --help).
DEFAULT_IDLE_BUDGET, DEFAULT_BUDGET, DEFAULT_SWAP_BUDGET = 1.2 * 1024, 1.5 * 1024, 512.0
UPLOAD_LIMIT = 50 * MIB  # MAX_UPLOAD_SIZE_MB, unchanged
PASSWORD = "benchmark-password-42"

# `up --enforce`: limits (MiB) that add up to the budget, from the measured light-workload
# peaks (api 487, worker 531, mlflow 373, postgres 57, redis 8, nginx 3), and swap allowed on
# top where the heavy workloads go beyond them (the API peaked at 791 MiB). PostgreSQL gets
# room for its shared buffers (32 MB here) and connections: at 56 MiB it was killed under
# concurrent load, and every request using the database failed until it had recovered.
ENFORCED_MEMORY = {"api": 480, "worker": 536, "mlflow": 376, "postgres": 112, "redis": 16,
                   "frontend": 16}  # fmt: skip
ENFORCED_SWAP = {"api": 384, "worker": 128, "mlflow": 64}

sys.path.insert(0, str(Path(__file__).resolve().parent))


# --- Docker helpers ------------------------------------------------------------------------


def compose(*args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    command = ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE_FILE),
               "--env-file", str(ENV_FILE), *args]  # fmt: skip
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env)  # fmt: skip
    if check and result.returncode != 0:
        sys.exit(f"docker compose {' '.join(args)} failed:\n{result.stderr[-2000:]}")
    return result.stdout


def container_ids() -> dict[str, str]:
    """service -> container id, for the running services of the project."""
    ids: dict[str, str] = {}
    for line in compose("ps", "--format", "{{.Service}} {{.ID}}").splitlines():
        service, short_id = line.split()
        full = subprocess.run(["docker", "inspect", "--format", "{{.Id}}", short_id],
                              capture_output=True, text=True, check=True)  # fmt: skip
        ids[service] = full.stdout.strip()
    return ids


def inspect_state(container_id: str) -> dict[str, Any]:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{json .State}}|{{.RestartCount}}", container_id],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    state, restarts = result.stdout.strip().rsplit("|", 1)
    data: dict[str, Any] = json.loads(state)
    # Missing values stay unknown (None), never "not killed" or "no restart".
    return {"oom_killed": data.get("OOMKilled"), "restarts": int(restarts) if restarts.strip().isdigit() else None,
            "status": data.get("Status")}  # fmt: skip


def ensure_credentials() -> None:
    if ENV_FILE.exists():
        return
    values = {
        "PRODLIKE_POSTGRES_PASSWORD": secrets.token_hex(24),
        "PRODLIKE_JWT_SECRET": secrets.token_hex(32),
        "PRODLIKE_S3_ACCESS_KEY": "ada" + secrets.token_hex(8),
        "PRODLIKE_S3_SECRET_KEY": secrets.token_hex(24),
    }
    ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    ENV_FILE.chmod(0o600)
    print(f"created {ENV_FILE.relative_to(ROOT)} (throwaway credentials for this local stack)")


# --- HTTP helpers --------------------------------------------------------------------------


def request(method: str, path: str, token: str | None = None, body: Any = None,
            raw: bytes | None = None, content_type: str = "application/json",
            timeout: float = 60, base: str | None = None, request_id: str | None = None) -> tuple[int, Any]:  # fmt: skip
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    # The module-level URLs are read at each call, so another stack can set them first.
    req = urllib.request.Request(f"{base or BASE}{path}", data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", content_type)
    if request_id:  # the API logs under this id (admission telemetry)
        req.add_header("X-Request-ID", request_id)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            return response.status, json.loads(payload) if payload else None
    except urllib.error.HTTPError as error:
        payload = error.read()
        try:
            return error.code, json.loads(payload) if payload else None
        except json.JSONDecodeError:
            return error.code, {"error": {"code": "NON_JSON", "message": payload[:200].decode()}}


def account(email_prefix: str) -> str:
    email = f"{email_prefix}-{uuid.uuid4().hex[:8]}@example.com"
    status, body = request("POST", "/api/v1/auth/register", body={"email": email, "password": PASSWORD})
    if status != 201:
        raise RuntimeError(f"registration refused: HTTP {status} {body}")
    status, body = request("POST", "/api/v1/auth/login", body={"email": email, "password": PASSWORD})
    if status != 200:
        raise RuntimeError(f"login failed: HTTP {status}")
    return str(body["access_token"])


def upload(token: str, path: Path, timeout: float = 600, request_id: str | None = None) -> tuple[int, Any]:
    boundary = uuid.uuid4().hex
    kind = "text/csv" if path.suffix == ".csv" else (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
               f"filename=\"{path.name}\"\r\nContent-Type: {kind}\r\n\r\n").encode()
    payload += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    return request("POST", "/api/v1/datasets/upload", token, raw=payload,
                   content_type=f"multipart/form-data; boundary={boundary}", timeout=timeout,
                   request_id=request_id)  # fmt: skip


def wait_job(token: str, job_id: str, timeout: float = 900) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status, job = request("GET", f"/api/v1/jobs/{job_id}", token)
        if status == 200 and job["status"] in {"succeeded", "failed", "cancelled"}:
            return dict(job)
        if time.monotonic() > deadline:
            raise TimeoutError(f"job {job_id} unfinished after {timeout}s")
        time.sleep(0.5)


def _between(job: dict[str, Any], first: str, last: str) -> float | None:
    from datetime import datetime

    if not job.get(first) or not job.get(last):
        return None
    begin = datetime.fromisoformat(job[first].replace("Z", "+00:00"))
    end = datetime.fromisoformat(job[last].replace("Z", "+00:00"))
    return (end - begin).total_seconds()


def job_seconds(job: dict[str, Any]) -> float | None:
    return _between(job, "started_at", "completed_at")  # in the worker, admission wait included


def queue_seconds(job: dict[str, Any]) -> float | None:
    return _between(job, "created_at", "started_at")  # in the broker's queue


def admission_telemetry(since: float) -> dict[str, dict[str, float]]:
    """Per job or request id: seconds waited for admission slots, and holding them (logs)."""
    from datetime import datetime, timezone

    stamp = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = compose("logs", "--no-color", "--no-log-prefix", "--since", stamp, "api", "worker",
                   check=False)  # fmt: skip
    found: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        event, key = record.get("message"), record.get("job_id") or record.get("request_id")
        if event not in ("admission_granted", "admission_released") or not key:
            continue
        entry = found.setdefault(key, {"waited": 0.0, "held": 0.0, "slots": 0})
        if event == "admission_granted":
            entry["waited"] += float(record.get("waited_seconds", 0))
            entry["slots"] += 1
        else:
            entry["held"] += float(record.get("held_seconds", 0))
    return found


def open_admissions(lease_seconds: int = 30) -> bool:
    """A kind whose admission state is missing, or was written by another Redis server, pauses
    for one lease after the first try (app/core/admission.py). Starts those pauses now, the way
    the first acquisition would, so the idle phase covers them. True when one was started."""
    script = ("local t = redis.call('TIME') "
              "local now = tonumber(t[1]) + tonumber(t[2]) / 1000000 "
              "local server = string.match(redis.call('INFO', 'server'), 'run_id:(%w+)') "
              "local started = 0 "
              "for _, key in ipairs(KEYS) do "
              "  if redis.call('HGET', key, 'server') ~= server or redis.call('HGET', key, 'opens') == false then "
              "    redis.call('HSET', key, 'server', server, 'opens', string.format('%.6f', now + tonumber(ARGV[1]))) "
              "    started = started + 1 "
              "  end "
              "end "
              "return started")  # fmt: skip
    kinds = [f"ada:admission:v2:{kind}" for kind in ("training", "upload", "query")]
    out = compose("exec", "-T", "redis", *REDIS_CLI, "EVAL", script, str(len(kinds)), *kinds,
                  str(lease_seconds))  # fmt: skip
    return out.strip() not in ("", "0")


# --- Generated inputs (deterministic) ------------------------------------------------------

REGIONS = ["North", "South", "East", "West", "Central", "Coast", "Hills", "Valley", ""]
CATEGORIES = [f"category_{i:02d}" for i in range(12)]


def make_max_csv(path: Path, limit: int = UPLOAD_LIMIT - 2 * MIB) -> Path:
    """A sales-like CSV just under the upload limit (about 700k rows)."""
    if path.exists():
        return path
    rng = random.Random(7)
    with path.open("w", encoding="utf-8", newline="") as out:
        out.write("order_id,order_date,region,category,quantity,unit_price,revenue,returned\n")
        row = 0
        while out.tell() < limit:
            row += 1
            quantity, price = rng.randint(1, 20), round(rng.uniform(1, 500), 2)
            out.write(f"{row},2025-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d},"
                      f"{rng.choice(REGIONS)},{rng.choice(CATEGORIES)},{quantity},{price},"
                      f"{round(quantity * price, 2)},{rng.choice(['Yes', 'No'])}\n")  # fmt: skip
    return path


def make_max_xlsx(path: Path, limit: int = UPLOAD_LIMIT - 4 * MIB, max_rows: int = 999_000) -> Path:
    """A spreadsheet close to the upload limit (numbers and text), streamed to disk."""
    if path.exists():
        return path
    rng = random.Random(11)
    columns = ["id", "amount", "quantity", "region", "category", "score", "ratio", "units",
               "label", "level", "price", "count"]  # fmt: skip
    letters = [chr(ord("A") + i) for i in range(len(columns))]

    def cell(ref: str, value: object) -> str:
        if isinstance(value, str):
            return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'
        return f'<c r="{ref}"><v>{value}</v></c>'

    parts = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',  # noqa: E501
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',  # noqa: E501
        "xl/workbook.xml": '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="data" sheetId="1" r:id="rId1"/></sheets></workbook>',  # noqa: E501
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',  # noqa: E501
    }
    with path.open("wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as book:
        for name, text in parts.items():
            book.writestr(name, text)
        with book.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as sheet:
            sheet.write(b'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')  # noqa: E501
            header = "".join(cell(f"{c}1", n) for c, n in zip(letters, columns, strict=True))
            sheet.write(f'<row r="1">{header}</row>'.encode())
            for row in range(2, max_rows + 2):
                values = [row - 1, round(rng.uniform(0, 1000), 2), rng.randint(0, 50),
                          rng.choice(REGIONS[:-1]), rng.choice(CATEGORIES), rng.randint(0, 100),
                          round(rng.random(), 4), rng.randint(1, 9), rng.choice(["a", "b", "c"]),
                          rng.choice(["low", "mid", "high"]), round(rng.uniform(1, 99), 2),
                          rng.randint(0, 10_000)]  # fmt: skip
                cells = "".join(cell(f"{c}{row}", v) for c, v in zip(letters, values, strict=True))
                sheet.write(f'<row r="{row}">{cells}</row>'.encode())
                if row % 20_000 == 0 and raw.tell() > limit:
                    break
            sheet.write(b"</sheetData></worksheet>")
    return path


def make_max_ml_csv(path: Path, rows: int = 50_000, numeric: int = 40, text: int = 10) -> Path:
    """ML_MAX_ROWS x ML_MAX_FEATURES: 40 numeric and 10 text features and a binary target."""
    if path.exists():
        return path
    rng = random.Random(13)
    names = [f"n{i}" for i in range(numeric)] + [f"t{i}" for i in range(text)]
    with path.open("w", encoding="utf-8", newline="") as out:
        out.write(",".join([*names, "label"]) + "\n")
        for _ in range(rows):
            nums = [rng.gauss(0, 1) for _ in range(numeric)]
            cats = [f"v{rng.randint(0, 9)}" for _ in range(text)]
            signal = nums[0] + 0.5 * nums[1] - 0.8 * (cats[0] in {"v0", "v1"}) + rng.gauss(0, 1)
            label = "Yes" if signal > 0.6 else "No"
            out.write(",".join([*(f"{v:.4f}" for v in nums), *cats, label]) + "\n")
    return path


# --- Sampling --------------------------------------------------------------------------------

SAMPLER_SOURCE = r'''
import json, os, signal, sys, time
ROOT = "/host-cgroup"
out_path = sys.argv[1]
targets = dict(arg.split("=", 1) for arg in sys.argv[2:])  # container id -> service
V1 = os.path.isdir(f"{ROOT}/memory")

def locate(cid):
    candidates = ([f"{ROOT}/memory/docker/{cid}"] if V1 else
                  [f"{ROOT}/system.slice/docker-{cid}.scope", f"{ROOT}/docker/{cid}"])
    return next((p for p in candidates if os.path.isdir(p)), None)

def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""

def stats(path):
    return {k: int(v) for k, v in (l.split() for l in read(f"{path}/memory.stat").splitlines() if l)}

def cgroup(path):
    s = stats(path)
    if V1:
        usage = int(read(f"{path}/memory.usage_in_bytes") or 0)
        swap = s.get("total_swap", 0)
        anon, shmem, file_ = s.get("total_rss", 0), s.get("total_shmem", 0), s.get("total_cache", 0)
        mapped, inactive = s.get("total_mapped_file", 0), s.get("total_inactive_file", 0)
        oom = next((int(l.split()[1]) for l in read(f"{path}/memory.oom_control").splitlines()
                    if l.startswith("oom_kill ") and l.split()[1].isdigit()), None)
    else:
        usage = int(read(f"{path}/memory.current") or 0)
        swap = int(read(f"{path}/memory.swap.current") or 0)
        anon, shmem, file_ = s.get("anon", 0), s.get("shmem", 0), s.get("file", 0)
        mapped, inactive = s.get("file_mapped", 0), s.get("inactive_file", 0)
        oom = next((int(l.split()[1]) for l in read(f"{path}/memory.events").splitlines()
                    if l.startswith("oom_kill ") and l.split()[1].isdigit()), None)
    # an unreadable OOM counter is null (unknown), never 0
    return {"anon": anon, "shmem": shmem, "file": file_, "mapped": mapped, "swap": swap,
            "working_set": max(0, usage - inactive), "oom_kill": oom}

def host():
    # A counter that could not be read or parsed is null (missing evidence), never 0, which
    # would read as "no memory" or "no swapping".
    info = {}
    for line in read("/proc/meminfo").splitlines():
        name, _, value = line.partition(":")
        if value.split() and value.split()[0].isdigit():
            info[name] = int(value.split()[0]) * 1024
    vm = {}
    for line in read("/proc/vmstat").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("pswpin", "pswpout") and parts[1].isdigit():
            vm[parts[0]] = int(parts[1])
    return {"total": info.get("MemTotal"), "available": info.get("MemAvailable"),
            "swap_total": info.get("SwapTotal"), "swap_free": info.get("SwapFree"),
            "swap_in_pages": vm.get("pswpin"), "swap_out_pages": vm.get("pswpout")}

def processes():
    # The host's process table (--pid host): each process's cgroup names its container.
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        groups = read(f"/proc/{pid}/cgroup")
        service = next((svc for cid, svc in targets.items() if cid in groups), None)
        if service is None:
            continue
        st = dict(l.split(":", 1) for l in read(f"/proc/{pid}/status").splitlines() if ":" in l)
        kb = lambda key: int(st.get(key, "0 kB").split()[0]) * 1024
        found.append({"service": service, "pid": int(pid), "name": st.get("Name", "").strip(),
                      "anon": kb("RssAnon"), "file": kb("RssFile"), "swap": kb("VmSwap")})
    return found

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
paths = {service: locate(cid) for cid, service in targets.items()}
with open(out_path, "a", buffering=1) as out:
    out.write(json.dumps({"cgroup": "v1" if V1 else "v2", "pid_namespace": "host" if
                          os.path.isdir("/proc/1") and read("/proc/1/comm").strip() != "python"
                          else "container", "missing": [s for s, p in paths.items() if not p]}) + "\n")
    tick = 0
    while True:
        now = time.time()
        for service, path in paths.items():
            if path and os.path.isdir(path):
                out.write(json.dumps({"t": round(now, 2), "kind": "cgroup", "service": service,
                                      **cgroup(path)}) + "\n")
        out.write(json.dumps({"t": round(now, 2), "kind": "host", **host()}) + "\n")
        if tick % 5 == 0:
            for proc in processes():
                out.write(json.dumps({"t": round(now, 2), "kind": "process", **proc}) + "\n")
        tick += 1
        time.sleep(max(0.0, 1.0 - (time.time() - now)))
'''


class Sampler:
    NAME = "ada-memory-sampler"

    def __init__(self, out: Path, ids: dict[str, str]) -> None:
        self.out, self.ids = out, ids

    def start(self) -> None:
        (self.out / "sampler.py").write_text(SAMPLER_SOURCE, encoding="utf-8")
        subprocess.run(["docker", "rm", "-f", self.NAME], capture_output=True)
        targets = [f"{cid}={service}" for service, cid in self.ids.items()]
        subprocess.run(
            ["docker", "run", "-d", "--name", self.NAME,
             *(["--cpuset-cpus", SAMPLER_CPUSET] if SAMPLER_CPUSET else []), "--user", "0",
             "--pid", "host",  # read-only: the process table, to attribute memory to processes
             "-v", "/sys/fs/cgroup:/host-cgroup:ro", "-v", f"{self.out.as_posix()}:/out",
             "--entrypoint", "python", SAMPLER_IMAGE, "/out/sampler.py", "/out/samples.jsonl",
             *targets],
            check=True, capture_output=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"},
        )  # fmt: skip

    def stop(self) -> None:
        subprocess.run(["docker", "stop", "-t", "5", self.NAME], capture_output=True)
        subprocess.run(["docker", "rm", "-f", self.NAME], capture_output=True)


class HealthProbe(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop_event = threading.Event()
        self.results: list[tuple[float, float, int]] = []  # (time, milliseconds, status)

    def run(self) -> None:
        while not self.stop_event.is_set():
            started = time.time()
            try:
                status, _ = request("GET", "/health", base=API_PROBE, timeout=10)
            except Exception:  # timeouts and resets count as failures
                status = 0
            self.results.append((started, (time.time() - started) * 1000, status))
            self.stop_event.wait(max(0.0, 1.0 - (time.time() - started)))


class ConnectionProbe(threading.Thread):
    """Client connections per database every 5 seconds (the pools' real use, docs/database.md)."""

    QUERY = ("SELECT coalesce(datname, '-') || '=' || count(*) FROM pg_stat_activity "
             "WHERE backend_type = 'client backend' GROUP BY datname")  # fmt: skip

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop_event = threading.Event()
        self.peaks: dict[str, int] = {}
        self.peak_total = 0
        self.polls = self.answered = 0  # an answer always counts the probe's own connection

    def run(self) -> None:
        while not self.stop_event.is_set():
            out = compose("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", "ada", "-tA", "-c",
                          self.QUERY, check=False)  # fmt: skip
            counts = {}
            for line in out.split():
                name, _, count = line.partition("=")
                if count.isdigit():
                    counts[name] = int(count)
            self.polls += 1
            self.answered += bool(counts)
            for name, count in counts.items():
                self.peaks[name] = max(self.peaks.get(name, 0), count)
            self.peak_total = max(self.peak_total, sum(counts.values()))
            self.stop_event.wait(5)


# --- Workloads -------------------------------------------------------------------------------


class Phases:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def run(self, name: str, group: str, function: Any, *args: Any) -> Any:
        print(f"[{time.strftime('%H:%M:%S')}] {name} ...", flush=True)
        started = time.time()
        try:
            ok, detail, extra = function(*args)
        except Exception as exc:  # a crashed workload is a failed one, not a crashed benchmark
            ok, detail, extra = False, f"{type(exc).__name__}: {exc}", {}
        item = {"name": name, "group": group, "start": started, "end": time.time(),
                "ok": ok, "detail": detail, **extra}  # fmt: skip
        self.items.append(item)
        print(f"    {'PASS' if ok else 'FAIL'} in {item['end'] - started:.0f} s - {detail}", flush=True)
        return item


def smoke(script: str) -> tuple[bool, str, dict[str, Any]]:
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / script), "--base-url", BASE],
                            capture_output=True, text=True, env={**os.environ,
                            "PYTHONDONTWRITEBYTECODE": "1"})  # fmt: skip
    tail = [line for line in result.stdout.splitlines() if "RESULT" in line or "[FAIL]" in line]
    return result.returncode == 0, " | ".join(tail)[-300:] or result.stderr[-300:], {}


def browser(out: Path) -> tuple[bool, str, dict[str, Any]]:
    (out / "e2e").mkdir(exist_ok=True)
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", BROWSER_NETWORK or f"{PROJECT}_default", "-e", "BASE_URL=http://frontend:8080",
         "-v", f"{(ROOT / 'frontend' / 'e2e').as_posix()}:/e2e:ro",
         "-v", f"{SAMPLE_DATA.as_posix()}:/sample_data:ro", "-v", f"{(out / 'e2e').as_posix()}:/out",
         "mcr.microsoft.com/playwright:v1.63.0-noble",
         "sh", "-c", "cd /tmp && npm i -s playwright@1.63.0 && node /e2e/smoke.mjs"],
        capture_output=True, text=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )  # fmt: skip
    tail = [line for line in result.stdout.splitlines() if "RESULT" in line or "[FAIL]" in line]
    return result.returncode == 0, " | ".join(tail)[-300:], {}


# MLflow runs started by this benchmark: the tracking check verifies these, not older ones.
CREATED_RUNS: list[str] = []
_runs_lock = threading.Lock()


def remember_run(run_id: str | None) -> None:
    if run_id:
        with _runs_lock:
            CREATED_RUNS.append(run_id)


def prediction_cache(models: int = 8) -> tuple[bool, str, dict[str, Any]]:
    token = account("bench-cache")
    status, body = upload(token, SAMPLE_DATA / "churn.csv")
    if status != 201:
        return False, f"upload HTTP {status}", {}
    dataset = body["dataset"]["id"]
    plan = {"task_type": "classification", "target_column": "churned",
            "feature_columns": ["tenure_months", "plan", "contract", "support_tickets"],
            "model_families": ["logistic_regression"]}  # fmt: skip
    ids = []
    for _ in range(models):
        status, body = request("POST", f"/api/v1/datasets/{dataset}/models", token, {"plan": plan},
                               timeout=300)  # fmt: skip
        if status != 201:
            return False, f"training HTTP {status} {str(body)[:120]}", {}
        ids.append(body["model_id"])
        remember_run(body.get("tracking", {}).get("run_id"))
    row = {"tenure_months": 3, "plan": "Basic", "contract": "Month-to-month", "support_tickets": 4}
    answers = []
    for model_id in ids + ids:  # twice: with a small cache, most loads come from the store
        status, body = request("POST", f"/api/v1/models/{model_id}/predictions", token, {"rows": [row]})
        if status != 200:
            return False, f"prediction HTTP {status}", {}
        answers.append(json.dumps(body["predictions"]))
    stable = answers[:models] == answers[models:]
    return stable, f"{models} models trained, {2 * models} predictions, stable={stable}", {}


class Heavy:
    """The largest inputs the default limits accept, alone and then concurrently."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.token = ""
        self.sales = self.churn = ""
        self.solo: dict[str, float] = {}
        self.solo_active: dict[str, float] = {}
        self.datasets: dict[str, str] = {}

    def setup(self) -> tuple[bool, str, dict[str, Any]]:
        self.token = account("bench-heavy")
        ids = []
        for name in ("sales.csv", "churn.csv"):
            status, body = upload(self.token, SAMPLE_DATA / name)
            if status != 201:
                return False, f"{name} upload HTTP {status}", {}
            ids.append(body["dataset"]["id"])
        self.sales, self.churn = ids
        for maker, name in ((make_max_csv, "max.csv"), (make_max_xlsx, "max.xlsx"),
                            (make_max_ml_csv, "max_ml.csv")):  # fmt: skip
            maker(self.data / name)
        sizes = {p.name: round(p.stat().st_size / MIB, 1) for p in self.data.iterdir()}
        return True, f"inputs (MiB): {sizes}", {"inputs_mib": sizes}

    def upload_max(self, name: str) -> tuple[bool, str, dict[str, Any]]:
        started = time.time()
        status, body = upload(self.token, self.data / name)
        seconds = time.time() - started
        if status != 201:
            return False, f"HTTP {status} {str(body)[:200]}", {"seconds": seconds}
        version = body.get("version", {})
        rows = version.get("row_count")
        self.datasets[name] = body["dataset"]["id"]
        return True, f"{rows} rows in {seconds:.0f} s", {"seconds": seconds, "rows": rows}

    def query_max(self, request_id: str | None = None, token: str | None = None,
                  dataset: str | None = None) -> tuple[bool, str, dict[str, Any]]:  # fmt: skip
        dataset = dataset or self.datasets.get("max.csv")
        if not dataset:
            return False, "no max.csv dataset", {}
        plan = {"group_by": [{"column": "region"}, {"column": "category"}],
                "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"},
                                 {"function": "count", "alias": "orders"},
                                 {"function": "avg", "column": "unit_price", "alias": "price"}],
                "order_by": [{"field": "revenue", "direction": "desc"}]}  # fmt: skip
        started = time.time()
        status, body = request("POST", f"/api/v1/datasets/{dataset}/query", token or self.token,
                               {"plan": plan}, timeout=120, request_id=request_id)  # fmt: skip
        seconds = time.time() - started
        if status != 200:
            return False, f"HTTP {status} {str(body)[:200]}", {"seconds": seconds}
        return True, f"{body.get('row_count')} groups in {seconds:.1f} s", {"seconds": seconds}

    def train_max(self, request_id: str | None = None) -> tuple[bool, str, dict[str, Any]]:
        dataset = self.datasets.get("max_ml.csv")
        if not dataset:
            return False, "no max_ml.csv dataset", {}
        features = [f"n{i}" for i in range(40)] + [f"t{i}" for i in range(10)]
        plan = {"task_type": "classification", "target_column": "label", "feature_columns": features}
        started = time.time()
        status, body = request("POST", f"/api/v1/datasets/{dataset}/models", self.token,
                               {"plan": plan}, timeout=600, request_id=request_id)  # fmt: skip
        seconds = time.time() - started
        if status != 201:
            code = (body or {}).get("error", {}).get("code")
            return False, f"HTTP {status} {code} after {seconds:.0f} s", {"seconds": seconds}
        remember_run(body.get("tracking", {}).get("run_id"))
        family = body["evaluation"]["selected_family"]
        return True, f"{family} selected in {seconds:.0f} s", {"seconds": seconds}

    # The four operations of the concurrency test, each timed alone first.
    def _ml_job(self) -> dict[str, Any]:
        status, job = request("POST", f"/api/v1/datasets/{self.churn}/jobs", self.token,
                              {"job_type": "ml", "question": "predict churn"})  # fmt: skip
        assert status == 202, f"ml job HTTP {status}"
        finished = wait_job(self.token, job["id"])
        remember_run(finished.get("mlflow_run_id"))
        return finished

    def _analysis_job(self) -> dict[str, Any]:
        status, job = request("POST", f"/api/v1/datasets/{self.sales}/jobs", self.token,
                              {"job_type": "analysis", "question": "total revenue by category"})
        assert status == 202, f"analysis job HTTP {status}"
        return wait_job(self.token, job["id"])

    def _training(self) -> dict[str, Any]:
        plan = {"task_type": "classification", "target_column": "churned",
                "feature_columns": ["tenure_months", "plan", "contract", "payment_method",
                                    "monthly_charges", "support_tickets", "has_streaming"]}
        request_id = f"bench-training-{uuid.uuid4().hex[:12]}"
        started = time.time()
        status, body = request("POST", f"/api/v1/datasets/{self.churn}/models", self.token,
                               {"plan": plan}, timeout=600, request_id=request_id)  # fmt: skip
        assert status == 201, f"training HTTP {status} {str(body)[:120]}"
        remember_run(body.get("tracking", {}).get("run_id"))
        return {"status": "succeeded", "seconds": time.time() - started, "request_id": request_id}

    def _upload(self) -> dict[str, Any]:
        request_id = f"bench-upload-{uuid.uuid4().hex[:12]}"
        started = time.time()
        status, body = upload(self.token, self.data / "max.csv", request_id=request_id)
        assert status == 201, f"upload HTTP {status} {str(body)[:120]}"
        return {"status": "succeeded", "seconds": time.time() - started, "request_id": request_id}

    OPERATIONS = ("ml job", "analysis job", "training", "upload")

    def _operation(self, name: str) -> dict[str, Any]:
        function = {"ml job": self._ml_job, "analysis job": self._analysis_job,
                    "training": self._training, "upload": self._upload}[name]  # fmt: skip
        started = time.time()
        result = function()
        result["wall_seconds"] = time.time() - started
        result["execution_seconds"] = job_seconds(result) or result.get("seconds")
        return result

    @staticmethod
    def _breakdown(result: dict[str, Any], admission: dict[str, dict[str, float]]) -> dict[str, Any]:
        """End to end = broker queue (jobs) + admission wait + active work + the rest (HTTP,
        polling, the workflow's other steps are part of the active time)."""
        slots = admission.get(result.get("id") or result.get("request_id") or "", {})
        waited = slots.get("waited", 0.0)
        return {"end_to_end": round(result["wall_seconds"], 2),
                "broker_queue": round(queue_seconds(result) or 0.0, 2),
                "admission_wait": round(waited, 2),
                "active": round(result["execution_seconds"] - waited, 2),
                "slots": int(slots.get("slots", 0)), "held": round(slots.get("held", 0.0), 2)}  # fmt: skip

    def alone(self) -> tuple[bool, str, dict[str, Any]]:
        since = time.time() - 2
        timings, results = {}, {}
        for name in self.OPERATIONS:
            result = self._operation(name)
            if result.get("status") != "succeeded":
                return False, f"{name} ended {result.get('status')}", {}
            timings[name] = result["execution_seconds"]
            results[name] = result
        self.solo.update(timings)
        admission = admission_telemetry(since)
        latency = {name: self._breakdown(r, admission) for name, r in results.items()}
        self.solo_active = {name: b["active"] for name, b in latency.items()}
        return (True, ", ".join(f"{k} {v:.1f} s" for k, v in timings.items()),
                {"alone": timings, "latency": latency})  # fmt: skip

    def concurrent(self) -> tuple[bool, str, dict[str, Any]]:
        results: dict[str, Any] = {}

        def worker(name: str) -> None:
            try:
                results[name] = self._operation(name)
            except Exception as exc:
                results[name] = {"status": f"error: {exc}"}

        since = time.time() - 2
        threads = [threading.Thread(target=worker, args=(name,)) for name in self.OPERATIONS]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        admission = admission_telemetry(since)
        ratios, waits, latency, active_ratios, ok = {}, {}, {}, {}, True
        for name in self.OPERATIONS:
            result = results.get(name, {})
            if result.get("status") != "succeeded":
                ok = False
                continue
            # P5's ratio, as in every earlier run: execution in the worker (or the request's own
            # time), admission wait included.
            ratios[name] = round(result["execution_seconds"] / max(self.solo[name], 0.1), 2)
            waits[name] = round(result["wall_seconds"] - result["execution_seconds"], 1)
            latency[name] = self._breakdown(result, admission)
            solo_active = self.solo_active.get(name)
            if solo_active:
                active_ratios[name] = round(latency[name]["active"] / max(solo_active, 0.1), 2)
        detail = (f"execution vs alone: {ratios}; active vs alone: {active_ratios}; "
                  f"admission wait: { {k: v['admission_wait'] for k, v in latency.items()} }"
                  if ok else f"failed: { {k: v.get('status') for k, v in results.items()} }")
        return ok, detail, {"ratios": ratios, "queue_wait_seconds": waits, "latency": latency,
                            "active_ratios": active_ratios}  # fmt: skip


MIN_FULL_OVERLAP_SECONDS = 5.0  # every slot held at once at least this long, or not achieved
# SERVER_BUSY answers a workload provokes on purpose: request id -> the error code it got. The
# acceptance run accepts a 503 only from this list (none of today's workloads provokes one).
PROVOKED_BUSY: dict[str, str] = {}


def _epoch(stamp: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def log_events(since: float, services: tuple[str, ...] = ("api", "worker")) -> dict[str, Any]:
    """The services' JSON log records since ``since``: whether the logs could be read at all,
    and how many lines looked like records but were not (evidence missing, never "nothing")."""
    from datetime import datetime, timezone

    stamp = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        text = compose("logs", "--no-color", "--no-log-prefix", "--since", stamp, *services)
        ok = True
    except SystemExit:  # compose(check=True) failed: the logs were not read
        text, ok = "", False
    records, malformed, other = [], 0, 0
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line.startswith("{"):
            other += 1  # a server's own startup line, not an application record
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            malformed += 1
    return {"ok": ok, "records": records, "malformed": malformed, "other_lines": other}


def admission_intervals(records: list[dict[str, Any]], kinds: dict[str, str]) -> tuple[dict[str, list[list[float]]], list[str]]:  # fmt: skip
    """kind -> [[granted, released], ...] for the given request or job ids (id -> kind), and the
    ids whose grant or release is missing from the logs (an incomplete measurement)."""
    granted: dict[str, float] = {}
    spans: dict[str, list[list[float]]] = {kind: [] for kind in set(kinds.values())}
    for record in records:
        key = record.get("job_id") or record.get("request_id")  # a job's own id first (worker records)
        if key not in kinds or "timestamp" not in record:
            continue
        if record.get("message") == "admission_granted":
            granted[key] = _epoch(record["timestamp"])
        elif record.get("message") == "admission_released" and key in granted:
            spans[kinds[key]].append([granted.pop(key), _epoch(record["timestamp"])])
    seen = {key for record in records for key in [record.get("job_id") or record.get("request_id")]
            if record.get("message") == "admission_released"}  # fmt: skip
    missing = sorted(set(granted) | {key for key in kinds if key not in seen})
    return spans, missing


def load_intervals(records: list[dict[str, Any]], request_ids: set[str]) -> list[list[float]]:
    """[[started, ended], ...] of the model loads (ml_model_loaded) of these requests."""
    return [[_epoch(r["timestamp"]) - float(r.get("load_seconds", 0)), _epoch(r["timestamp"])] for r in records
            if r.get("message") == "ml_model_loaded" and r.get("request_id") in request_ids]  # fmt: skip


def occupancy(spans: dict[str, list[list[float]]], expected: dict[str, int],
              core: tuple[str, ...] = ("upload", "training")) -> dict[str, Any]:  # fmt: skip
    """How many steps of each kind held a slot at once (peaks); the core window, the longest
    stretch in which the long steps (``core``) held all their slots without a break; and, within
    it, how long every kind held all its slots at once (summed: back-to-back queries leave gaps
    of a fraction of a second between one release and the next grant)."""
    points = sorted({t for kind_spans in spans.values() for span in kind_spans for t in span})
    peaks = {kind: 0 for kind in expected}
    segments = []  # (start, end, core held, all held)
    for a, b in zip(points, points[1:], strict=False):
        middle = (a + b) / 2
        counts = {kind: sum(1 for s, e in spans.get(kind, []) if s <= middle < e) for kind in expected}
        for kind, count in counts.items():
            peaks[kind] = max(peaks[kind], count)
        segments.append((a, b, all(counts[k] >= expected[k] for k in core if k in expected),
                         all(counts[k] >= n for k, n in expected.items())))  # fmt: skip
    window: list[float] = []
    start: float | None = None
    for a, b, core_held, _ in segments:
        if core_held:
            start = a if start is None else start
            if not window or b - start > window[1] - window[0]:
                window = [start, b]
        else:
            start = None
    full = sum(b - a for a, b, _, all_held in segments if all_held and window and window[0] <= a and b <= window[1])
    return {"peaks": peaks, "expected": expected, "window": window,
            "core_seconds": round(window[1] - window[0], 1) if window else 0.0, "full_seconds": round(full, 1)}  # fmt: skip


def _peak(spans: list[list[float]]) -> int:
    edges = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans])
    level = peak = 0
    for _, step in edges:
        level += step
        peak = max(peak, level)
    return peak


def _setting(name: str, default: int) -> int:
    value = compose("exec", "-T", "api", "printenv", name, check=False).strip()
    return int(value) if value.isdigit() else default


CAPACITY_DEFAULTS = {"ADMISSION_UPLOAD_SLOTS": 1, "ADMISSION_QUERY_SLOTS": 2, "ADMISSION_TRAINING_SLOTS": 1,
                     "ML_MAX_MODEL_LOADS": 2, "ADMISSION_LEASE_SECONDS": 30}  # the application's defaults


def capacity() -> dict[str, int]:
    """How many heavy steps of each kind and model loads may run at once, and the admission lease:
    the api container's settings (the application's defaults where unset). The acceptance run
    (scripts/acceptance.py) replaces this with the release's validated runtime configuration."""
    return {name: _setting(name, default) for name, default in CAPACITY_DEFAULTS.items()}


def combined_maximum(heavy: "Heavy", data: Path) -> tuple[bool, str, dict[str, Any]]:
    """Every kind of heavy step at its largest, holding every slot at once, with model loads in
    that window (the acceptance A1; docs/testing.md, "The A0-A9 harness").

    The largest spreadsheet upload (the mixed-type one at the limit) starts first; once the logs
    show its slot granted, the 50,000 x 50 explicit training and an ML job (the training slot,
    in turn) start, one loop of the largest query per query slot, each its own account (paced
    under the per-user limit), keeps those slots busy for as long as the upload runs, and
    predictions from models that are not in the cache (one for each load the release allows,
    at least four) load at once. The slots and the loads are capacity()'s: the release's own.
    Afterwards the logs give each step's slot interval (admission_granted to
    admission_released) and each load's (ml_model_loaded). Achieved only if the upload and the
    training held their slots together for at least MIN_FULL_OVERLAP_SECONDS (the core window),
    every slot was held at once for at least that long within it, and as many loads as
    ML_MAX_MODEL_LOADS allows overlapped in it; otherwise the phase fails as an incomplete
    capacity test, whatever the requests answered."""
    if not heavy.datasets.get("max.csv") or not heavy.datasets.get("max_ml.csv"):
        return False, "the largest inputs were not uploaded", {}
    spreadsheet = make_mixed_xlsx(data / "mixed_max_480mib.xlsx")  # as the mixed-type phase
    plan = {"task_type": "classification", "target_column": "churned",
            "feature_columns": ["tenure_months", "plan", "contract", "support_tickets"],
            "model_families": ["logistic_regression"]}  # fmt: skip
    limits = capacity()
    # As many loads at once as the release allows, never fewer: one cold model for each (at least
    # four, more than the cache holds: ML_MODEL_CACHE_SIZE).
    loads_wanted = limits["ML_MAX_MODEL_LOADS"]
    models = []
    for _ in range(max(4, loads_wanted)):
        status, body = request("POST", f"/api/v1/datasets/{heavy.churn}/models", heavy.token,
                               {"plan": plan}, timeout=300)  # fmt: skip
        if status != 201:
            return False, f"model for the load burst: HTTP {status}", {}
        models.append(body["model_id"])
    expected = {"upload": limits["ADMISSION_UPLOAD_SLOTS"], "query": limits["ADMISSION_QUERY_SLOTS"],
                "training": limits["ADMISSION_TRAINING_SLOTS"]}  # fmt: skip
    # One account per query loop: each user may ask QUERY_MAX_PER_USER_PER_MINUTE queries (60),
    # so the loops are paced under it, and several users are what fills every slot anyway.
    pace = 60 / max(1, _setting("QUERY_MAX_PER_USER_PER_MINUTE", 60) - 12)
    askers = [(heavy.token, heavy.datasets["max.csv"])]
    for _ in range(expected["query"] - 1):
        token = account("bench-combined")
        status, body = upload(token, data / "max.csv")
        if status != 201:
            return False, f"the largest CSV for another query account: HTTP {status}", {}
        askers.append((token, body["dataset"]["id"]))
    row = {"tenure_months": 3, "plan": "Basic", "contract": "Month-to-month", "support_tickets": 4}
    run = uuid.uuid4().hex[:8]
    kinds: dict[str, str] = {}  # request or job id -> admission kind
    predictions: set[str] = set()
    outcomes: dict[str, Any] = {}
    upload_done = threading.Event()
    lock = threading.Lock()
    since = time.time() - 1

    def timed(name: str, work: Any) -> None:
        started = time.time()
        try:
            ok, detail = work()
        except Exception as exc:  # recorded, not raised: the other steps go on
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        outcomes[name] = {"ok": ok, "detail": str(detail)[:160], "seconds": round(time.time() - started, 1),
                          "started": round(started, 2)}  # fmt: skip

    def upload_step() -> tuple[bool, str]:
        try:
            kinds[f"comb-{run}-upload"] = "upload"
            status, _ = upload(heavy.token, spreadsheet, request_id=f"comb-{run}-upload")
            return status == 201, f"HTTP {status}"
        finally:
            upload_done.set()

    def query_loop(slot: int, token: str, dataset: str) -> Any:
        def loop() -> tuple[bool, str]:
            done = 0
            while done == 0 or (not upload_done.is_set() and done < 400):
                started = time.time()
                request_id = f"comb-{run}-query{slot}-{done}"
                ok, detail, _ = heavy.query_max(request_id=request_id, token=token, dataset=dataset)
                if not ok:  # refused before or after its slot: the loop fails (and says why)
                    return False, f"query {done}: {detail}"
                with lock:
                    kinds[request_id] = "query"  # answered: its slot interval must be in the logs
                done += 1
                time.sleep(max(0.0, pace - (time.time() - started)))
            return True, f"{done} queries"
        return loop

    def train_step() -> tuple[bool, str]:
        kinds[f"comb-{run}-train"] = "training"
        ok, detail, _ = heavy.train_max(request_id=f"comb-{run}-train")
        return ok, detail

    def job_step() -> tuple[bool, str]:
        result = heavy._ml_job()
        with lock:
            kinds[str(result.get("id"))] = "training"
        return result.get("status") == "succeeded", str(result.get("status"))

    def predict_step(index: int, model_id: str) -> Any:
        def predict() -> tuple[bool, str]:
            request_id = f"comb-{run}-predict{index}"
            predictions.add(request_id)
            status, _ = request("POST", f"/api/v1/models/{model_id}/predictions", heavy.token, {"rows": [row]},
                                timeout=180, request_id=request_id)  # fmt: skip
            return status == 200, f"HTTP {status}"
        return predict

    first = threading.Thread(target=timed, args=("upload: mixed spreadsheet at the limit", upload_step))
    first.start()
    granted = False
    for _ in range(120):  # the upload must hold its slot before anything else starts
        records = log_events(since, ("api",))["records"]
        if any(r.get("request_id") == f"comb-{run}-upload" and r.get("message") == "admission_granted" for r in records):
            granted = True
            break
        if upload_done.is_set():
            break
        time.sleep(1)
    others = [threading.Thread(target=timed, args=(name, work)) for name, work in (
        ("training: 50k x 50", train_step), ("ml job", job_step),
        *[(f"query loop {i + 1}", query_loop(i + 1, token, dataset)) for i, (token, dataset) in enumerate(askers)],
        *[(f"prediction {i + 1} (cold model)", predict_step(i + 1, m)) for i, m in enumerate(models)])]  # fmt: skip
    for thread in others:
        thread.start()
    for thread in [first, *others]:
        thread.join()

    logs = log_events(since)
    spans, unpaired = admission_intervals(logs["records"], dict(kinds))
    overlap = occupancy(spans, expected)
    loads = load_intervals(logs["records"], predictions)
    window = overlap["window"]
    loads_in_window = [span for span in loads if window and span[0] < window[1] and span[1] > window[0]]
    measured = {"expected": expected, "peaks": overlap["peaks"], "window": window,
                "core_seconds": overlap["core_seconds"], "full_seconds": overlap["full_seconds"], "model_loads": len(loads),
                "model_loads_peak": _peak(loads), "model_loads_peak_in_window": _peak(loads_in_window),
                "model_loads_wanted": loads_wanted, "intervals": spans, "load_intervals": loads,
                "upload_granted_first": granted, "unpaired": unpaired,
                "logs": {k: v for k, v in logs.items() if k != "records"}}  # fmt: skip
    problems = [name for name, outcome in outcomes.items() if not outcome["ok"]]
    if not logs["ok"] or logs["malformed"]:
        problems.append(f"logs not read completely (ok={logs['ok']}, malformed={logs['malformed']})")
    if not granted:
        problems.append("the upload was not admitted before the other steps started")
    if unpaired:
        problems.append(f"slot intervals incomplete for {len(unpaired)} steps")
    if overlap["core_seconds"] < MIN_FULL_OVERLAP_SECONDS or overlap["full_seconds"] < MIN_FULL_OVERLAP_SECONDS:
        problems.append(f"the upload and the training held their slots together for {overlap['core_seconds']} s, "
                        f"every slot at once for {overlap['full_seconds']} s of it (at least "
                        f"{MIN_FULL_OVERLAP_SECONDS} each; peaks {overlap['peaks']} of {expected})")  # fmt: skip
    if measured["model_loads_peak_in_window"] < loads_wanted:
        problems.append(f"{measured['model_loads_peak_in_window']} model loads at once in that window "
                        f"(at least {loads_wanted})")  # fmt: skip
    detail = (f"upload and training together for {overlap['core_seconds']} s, every slot at once for "
              f"{overlap['full_seconds']} s of it, {measured['model_loads_peak_in_window']} loads at once in it"
              if not problems else "NOT ACHIEVED: " + "; ".join(problems))  # fmt: skip
    return not problems, detail, {"combined": outcomes, "overlap": measured}


_XLSX_STATIC = {
    "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',  # noqa: E501
    "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',  # noqa: E501
    "xl/workbook.xml": '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="data" sheetId="1" r:id="rId1"/></sheets></workbook>',  # noqa: E501
    "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',  # noqa: E501
    # Style 1 is Excel's built-in date format (14), so openpyxl reads those cells as dates.
    "xl/styles.xml": '<?xml version="1.0" encoding="UTF-8"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',  # noqa: E501
}


def _column(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(ord("A") + rest) + name
    return name


def _xml_cell(ref: str, value: Any) -> str:
    """A cell as Excel stores it: numbers, booleans, inline text, styled dates, formulas, errors."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return f'<c r="{ref}" t="b"><v>{int(value)}</v></c>'
    if isinstance(value, int | float):
        return f'<c r="{ref}"><v>{value}</v></c>'
    kind, payload = value if isinstance(value, tuple) else ("text", value)
    if kind == "date":  # an Excel day number shown with the date style
        return f'<c r="{ref}" s="1"><v>{payload}</v></c>'
    if kind == "formula":  # never calculated: no cached value
        return f'<c r="{ref}"><f>{xml_escape(payload)}</f></c>'
    if kind == "error":
        return f'<c r="{ref}" t="e"><v>{xml_escape(payload)}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xml_escape(payload)}</t></is></c>'


def write_xlsx(path: Path, rows: list[list[Any]], filler: bytes = b"") -> Path:
    with path.open("wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as book:
        for name, text in _XLSX_STATIC.items():
            book.writestr(name, text)
        with book.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as sheet:
            sheet.write(b'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')  # noqa: E501
            for number, row in enumerate(rows, start=1):
                cells = "".join(_xml_cell(f"{_column(i)}{number}", v) for i, v in enumerate(row))
                sheet.write(f'<row r="{number}">{cells}</row>'.encode())
            sheet.write(b"</sheetData>" + filler + b"</worksheet>")
    return path


def make_mixed_xlsx(path: Path, limit: int = UPLOAD_LIMIT - 4 * MIB, max_rows: int = 999_000,
                    columns: int = 12, sheet_limit: int = 480 * MIB) -> Path:  # fmt: skip
    """Close to the upload limit, and every column mixes numbers, text, dates and booleans
    (so each is kept as exact text): the costliest spreadsheet the limits accept. Stops before
    the compressed file reaches the upload limit or the sheet the 512 MiB uncompressed limit."""
    if path.exists():
        return path
    with path.open("wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as book:
        for name, text in _XLSX_STATIC.items():
            book.writestr(name, text)
        with book.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as sheet:
            sheet.write(b'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')  # noqa: E501
            header = "".join(_xml_cell(f"{_column(c)}1", f"c{c}") for c in range(columns))
            sheet.write(f'<row r="1">{header}</row>'.encode())
            written = 0
            for row in range(2, max_rows + 2):
                kinds = (row, f"t{row}", ("date", 45_000 + row % 3_000), row % 2 == 0)
                cells = "".join(_xml_cell(f"{_column(c)}{row}", kinds[(row + c) % 4])
                                for c in range(columns))  # fmt: skip
                line = f'<row r="{row}">{cells}</row>'.encode()
                sheet.write(line)
                written += len(line)
                if written > sheet_limit or (row % 20_000 == 0 and raw.tell() > limit):
                    break
            sheet.write(b"</sheetData></worksheet>")
    return path


def mixed_spreadsheet_at_the_limit(token: str, data: Path) -> tuple[bool, str, dict[str, Any]]:
    path = make_mixed_xlsx(data / "mixed_max_480mib.xlsx")
    started = time.time()
    status, body = upload(token, path)
    seconds = time.time() - started
    version = (body or {}).get("version", {})
    types = {c["dtype"] for c in version.get("columns", [])}
    ok = status == 201 and types == {"string"}
    detail = (f"{version.get('row_count')} rows x {version.get('column_count')} columns, all text, "
              f"in {seconds:.0f} s ({path.stat().st_size / MIB:.1f} MiB)" if ok
              else f"HTTP {status} {str(body)[:200]}")  # fmt: skip
    return ok, detail, {"seconds": seconds, "rows": version.get("row_count"),
                        "file_mib": round(path.stat().st_size / MIB, 1)}  # fmt: skip


def adversarial_spreadsheets(token: str, data: Path) -> tuple[bool, str, dict[str, Any]]:
    """Mixed types, formulas, errors, huge cells and ragged rows; too wide; too compressible."""
    rng = random.Random(17)
    long_text = "x" * 32_767  # the longest text an Excel cell may hold
    rows: list[list[Any]] = [["id", "when", "amount", "flag", "note", "formula", "error", "ragged"]]
    for i in range(1, 2001):
        when: Any = ("date", 45_000 + i)
        if i == 7:
            when = 0  # a number among dates: kept as exactly "0", never 1970-01-01
        elif i == 8:
            when = "n/a"
        row = [i, when, i if i % 2 else i + 0.25, i % 3 == 0, long_text if i % 500 == 0 else f"n{i}",
               ("formula", f"B{i + 1}*2"), ("error", "#DIV/0!") if i % 50 == 0 else i,
               "end" if i % 4 == 0 else None]  # fmt: skip
        rows.append(row[: rng.randint(6, 8)] if i % 10 == 0 else row)  # some rows end early
    mixed = write_xlsx(data / "adversarial_mixed.xlsx", rows)
    wide = write_xlsx(data / "adversarial_wide.xlsx", [[f"c{i}" for i in range(501)], [1] * 501])
    # 30 MiB of one repeated character inside the sheet: a compression ratio far above 250.
    bomb = write_xlsx(data / "adversarial_ratio.xlsx", [["a"], [1]], filler=b" " * (30 * MIB))

    findings: dict[str, Any] = {}
    status, body = upload(token, mixed)
    types = {c["name"]: c["dtype"] for c in (body or {}).get("version", {}).get("columns", [])}
    findings["mixed"] = {"status": status, "types": types}
    expected = {"id": "int64", "when": "string", "amount": "double", "flag": "bool",
                "note": "string", "formula": "string", "error": "string", "ragged": "string"}  # fmt: skip
    ok = status == 201 and types == expected
    status, body = upload(token, wide)
    findings["wide"] = {"status": status, "code": (body or {}).get("error", {}).get("code")}
    ok = ok and status == 422 and findings["wide"]["code"] == "DATASET_LIMIT_EXCEEDED"
    status, body = upload(token, bomb)
    findings["ratio"] = {"status": status, "code": (body or {}).get("error", {}).get("code")}
    ok = ok and status in (415, 422)
    return ok, json.dumps(findings)[:300], {"adversarial": findings}


def mlflow_check(run_ids: list[str], since: float) -> tuple[bool, str, dict[str, Any]]:
    """Every run this benchmark created is in MLflow: finished, params, metrics, the model."""
    if not run_ids:
        return False, "no run was recorded during this benchmark", {}
    script = (
        "import json, sys, urllib.request as u\n"
        "base = 'http://127.0.0.1:5000/api/2.0/mlflow'\n"
        "def get(p): return json.load(u.urlopen(base + p, timeout=20))\n"
        "ui = u.urlopen('http://127.0.0.1:5000/', timeout=20).status\n"
        "out = []\n"
        "for run_id in sys.argv[1:]:\n"
        "    run = get('/runs/get?run_id=' + run_id)['run']\n"
        "    model = [a['path'] for a in get('/artifacts/list?run_id=' + run_id + '&path=model')"
        ".get('files', [])]\n"
        "    out.append({'run_id': run_id, 'status': run['info']['status'], "
        "'start': run['info']['start_time'] / 1000, 'params': len(run['data'].get('params', [])), "
        "'metrics': len(run['data'].get('metrics', [])), 'mlmodel': 'model/MLmodel' in model})\n"
        "print(json.dumps({'ui': ui, 'runs': out}))\n"
    )
    output = compose("exec", "-T", "mlflow", "python", "-c", script, *run_ids)
    info = json.loads(output.strip().splitlines()[-1])
    bad = [r["run_id"] for r in info["runs"] if not (
        r["status"] == "FINISHED" and r["start"] >= since - 5 and r["params"] > 0
        and r["metrics"] > 0 and r["mlmodel"])]  # fmt: skip
    ok = info["ui"] == 200 and len(info["runs"]) == len(run_ids) and not bad
    detail = f"{len(run_ids)} runs created by this benchmark, {len(bad)} incomplete; UI {info['ui']}"
    return ok, detail, {"mlflow": {"ui": info["ui"], "checked": len(run_ids), "incomplete": bad}}


# --- Analysis --------------------------------------------------------------------------------

# Settings recorded with the results: what decides memory and capacity, never a secret.
_SETTING_PREFIXES = ("APP_ENV", "LLM_PROVIDER", "AGENT_PLANNER", "CELERY_WORKER_CONCURRENCY", "ML_",
                     "ANALYSIS_", "ADMISSION_", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                     "MALLOC_ARENA_MAX", "DB_POOL_SIZE", "DB_MAX_OVERFLOW", "MLFLOW_SERVER_",
                     "MLFLOW_SQLALCHEMYSTORE_", "MLFLOW_WORKERS", "MAX_UPLOAD_SIZE_MB",
                     "DATASET_MAX_", "REGISTER_MAX_PER_IP_PER_HOUR")  # fmt: skip
_NEVER_RECORDED = ("PASSWORD", "SECRET", "TOKEN", "KEY", "URL", "URI", "DSN")


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _notable(counters: dict[str, Any], quiet: Any) -> dict[str, Any]:
    """The services whose counter is not the quiet value, an unknown (None) one included."""
    return {service: value for service, value in counters.items() if value is None or value != quiet}


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def configuration(measured: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    """What was tested: Docker host, images, limits, CPU pinning and settings per container."""
    info = json.loads(subprocess.run(["docker", "info", "--format", "{{json .}}"],
                                     capture_output=True, text=True, check=True).stdout)  # fmt: skip
    containers = {}
    for service, cid in measured.items():
        data = json.loads(subprocess.run(["docker", "inspect", cid], capture_output=True, text=True,
                                         check=True).stdout)[0]  # fmt: skip
        env = dict(item.split("=", 1) for item in data["Config"].get("Env", []) if "=" in item)
        settings = {k: v for k, v in sorted(env.items()) if k.startswith(_SETTING_PREFIXES)
                    and not any(word in k for word in _NEVER_RECORDED)}  # fmt: skip
        host = data["HostConfig"]
        containers[service] = {
            "image": data["Config"]["Image"], "image_id": data["Image"],
            "cpuset": host.get("CpusetCpus"), "memory_limit": host.get("Memory"),
            "memory_swap_limit": host.get("MemorySwap"), "settings": settings,
        }  # fmt: skip
    return {
        "docker": {k: info.get(k) for k in ("ServerVersion", "OperatingSystem", "KernelVersion",
                                            "Architecture", "NCPU", "MemTotal", "CgroupVersion",
                                            "CgroupDriver")},  # fmt: skip
        "containers": containers,
        "compose_file_sha256": _sha256(COMPOSE_FILE),
        "benchmark_sha256": _sha256(Path(__file__)),
        "python": sys.version.split()[0],
        "arguments": {k: v for k, v in vars(args).items() if k != "func"},
    }


def load_samples(path: Path) -> tuple[dict[str, Any], list[Any], list[Any], list[Any]]:
    """(header, cgroup samples, VM memory samples, process samples)."""
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    header = lines[0] if lines and "cgroup" in lines[0] and "kind" not in lines[0] else {}
    kinds = {"cgroup": [], "host": [], "process": []}  # type: dict[str, list[Any]]
    for line in lines:
        kind = line.get("kind") or ("cgroup" if "service" in line else None)
        if kind in kinds:
            kinds[kind].append(line)
    return header, kinds["cgroup"], kinds["host"], kinds["process"]


def aggregate(samples: list[dict[str, Any]], start: float, end: float) -> dict[str, Any]:
    """Peak of the summed application containers (per one-second tick) in [start, end]."""
    ticks: dict[int, dict[str, dict[str, int]]] = {}
    for s in samples:
        if start <= s["t"] <= end:
            ticks.setdefault(int(s["t"]), {})[s["service"]] = s
    best = {"memory": 0.0, "working_set": 0.0, "swap": 0.0}
    per_service: dict[str, float] = {}
    for tick in ticks.values():
        app = [tick[name] for name in APP_SERVICES if name in tick]
        if len(app) < len(APP_SERVICES):
            continue  # a partial tick (sampling in progress) would understate the sum
        best["memory"] = max(best["memory"], sum(s["anon"] + s["shmem"] for s in app) / MIB)
        best["working_set"] = max(best["working_set"], sum(s["working_set"] for s in app) / MIB)
        best["swap"] = max(best["swap"], sum(s["swap"] for s in app) / MIB)
        for s in app:
            per_service[s["service"]] = max(per_service.get(s["service"], 0.0),
                                            (s["anon"] + s["shmem"]) / MIB)  # fmt: skip
    return {k: round(v, 1) for k, v in best.items()} | {
        "per_service": {k: round(v, 1) for k, v in sorted(per_service.items())}}


def telemetry(header: dict[str, Any], cgroups: list[Any], hosts: list[Any], procs: list[Any],
              probe: list[tuple[float, float, int]], start: float, end: float) -> dict[str, Any]:  # fmt: skip
    """Every measurement the verdict relies on is there, without gaps."""
    seconds = max(1.0, end - start)
    problems: list[str] = []
    if not header:
        problems.append("the sampler wrote no header")
    elif header.get("missing"):
        problems.append(f"no cgroup found for {header['missing']}")
    counts, gaps = {}, {}
    for service in APP_SERVICES + OUTSIDE_BUDGET:
        times = sorted(s["t"] for s in cgroups if s["service"] == service)
        counts[service] = len(times)
        gaps[service] = round(max((b - a for a, b in zip(times, times[1:], strict=False)), default=seconds), 1)
        if len(times) < 0.9 * seconds:
            problems.append(f"{service}: {len(times)} samples in {seconds:.0f} s")
        if gaps[service] > 5:
            problems.append(f"{service}: a {gaps[service]} s gap between samples")
    if len(hosts) < 0.9 * seconds:
        problems.append(f"VM memory: {len(hosts)} samples in {seconds:.0f} s")
    unread = sum(1 for h in hosts if any(not isinstance(h.get(k), int) for k in HOST_COUNTERS))
    if unread:
        problems.append(f"VM memory: {unread} samples without every memory and swap counter")
    for service in ("api", "worker", "mlflow"):
        if not any(p["service"] == service for p in procs):
            problems.append(f"{service}: no process samples")
    if len(probe) < 0.5 * seconds:
        problems.append(f"/health: {len(probe)} probes in {seconds:.0f} s")
    return {"complete": not problems, "problems": problems, "samples": counts,
            "largest_gap_seconds": gaps, "vm_samples": len(hosts), "process_samples": len(procs),
            "probes": len(probe), "pid_namespace": header.get("pid_namespace")}  # fmt: skip


TIMED_PHASES = ("heavy: four operations alone", "heavy: concurrency")


def integrity(samples: list[Any], phases: list[dict[str, Any]], containers: dict[str, Any] | None,
              connections: dict[str, Any] | None) -> tuple[list[str], list[str]]:  # fmt: skip
    """Whether the measurement is what it claims: (problems, checks this run's files cannot
    answer, for runs recorded before the check existed)."""
    problems: list[str] = []
    unanswered: list[str] = []
    start, end = phases[0]["start"], phases[-1]["end"]
    if containers is None:
        unanswered.append("the containers at the end of the run (not recorded)")
    else:
        replaced = sorted(service for service, cid in containers["at_start"].items()
                          if containers["at_end"].get(service) != cid)  # fmt: skip
        if replaced:
            problems.append(f"containers replaced during the run: {replaced}")
    for service in APP_SERVICES + OUTSIDE_BUDGET:
        values = [s["anon"] + s["shmem"] for s in samples if s["service"] == service and start <= s["t"] <= end]
        empty = sum(1 for value in values if value == 0)
        if empty:
            problems.append(f"{service}: {empty} samples read no memory")
        if service in ("api", "worker") and len(values) > 60 and len(set(values)) == 1:
            problems.append(f"{service}: the same memory in all {len(values)} samples")
    if connections is None:
        unanswered.append("the PostgreSQL connection probe (not recorded)")
    elif "polls" not in connections:
        if not connections.get("peak_total"):
            problems.append("the PostgreSQL connection probe never answered")
        unanswered.append("how often the PostgreSQL connection probe answered (not recorded)")
    elif connections["answered"] == 0 or connections["answered"] < 0.5 * connections["polls"]:
        problems.append(f"the PostgreSQL connection probe answered {connections['answered']} of "
                        f"{connections['polls']} times")  # fmt: skip
    for name in TIMED_PHASES:
        phase = next((p for p in phases if p["name"] == name), None)
        if phase is None or not phase["ok"]:
            continue  # skipped, or failed (P1)
        if "latency" not in phase:
            unanswered.append(f"{name}: admission telemetry per operation (not recorded)")
            continue
        latency = phase["latency"]
        missing = sorted(set(Heavy.OPERATIONS) - set(latency))
        if missing:
            problems.append(f"{name}: no timing for {missing}")
        for operation, timing in latency.items():
            if timing["slots"] < 1:
                problems.append(f"{name}: no admission telemetry for {operation}")
            if timing["active"] < 0:
                problems.append(f"{name}: {operation} has a negative active time ({timing['active']} s)")
    return problems, unanswered


def latency_by_phase(probe: list[tuple[float, float, int]], phases: list[dict[str, Any]]) -> dict[str, Any]:
    result = {}
    for p in phases:
        inside = [(ms, status) for t, ms, status in probe if p["start"] <= t <= p["end"]]
        ok = sorted(ms for ms, status in inside if status == 200)
        result[p["name"]] = {
            "probes": len(inside), "failed": sum(1 for _, status in inside if status != 200),
            "p50_ms": round(ok[len(ok) // 2], 1) if ok else None,
            "p95_ms": round(ok[int(0.95 * (len(ok) - 1))], 1) if ok else None,
            "max_ms": round(ok[-1], 1) if ok else None,
        }  # fmt: skip
    return result


def host_memory(hosts: list[Any], start: float, end: float) -> dict[str, Any]:
    """The Docker VM's memory (the test machine, not the target server); pages are 4 KiB. Only
    samples with every counter count (one without is a telemetry problem, P0)."""
    window = [h for h in hosts if start <= h["t"] <= end and all(isinstance(h.get(k), int) for k in HOST_COUNTERS)]
    if not window:
        return {}
    pages = [(h["t"], h["swap_in_pages"], h["swap_out_pages"]) for h in window]
    rate = max(((b[1] - a[1]) / max(b[0] - a[0], 0.001) for a, b in zip(pages, pages[1:])), default=0.0)
    return {"total_mib": round(window[0]["total"] / MIB),
            "min_available_mib": round(min(h["available"] for h in window) / MIB),
            "max_swap_used_mib": round(max(h["swap_total"] - h["swap_free"] for h in window) / MIB, 1),
            "swapped_in_mib": round((pages[-1][1] - pages[0][1]) * 4096 / MIB, 1),
            "swapped_out_mib": round((pages[-1][2] - pages[0][2]) * 4096 / MIB, 1),
            "max_swap_in_pages_per_second": round(rate, 1)}


def top_processes(procs: list[Any], start: float, end: float, keep: int = 3) -> dict[str, Any]:
    peaks: dict[tuple[str, int, str], float] = {}
    for p in procs:
        if start <= p["t"] <= end:
            key = (p["service"], p["pid"], p["name"])
            peaks[key] = max(peaks.get(key, 0.0), p["anon"] / MIB)
    result: dict[str, list[dict[str, Any]]] = {}
    for (service, pid, name), anon in sorted(peaks.items(), key=lambda item: -item[1]):
        if len(result.setdefault(service, [])) < keep:
            result[service].append({"name": name, "pid": pid, "anon_mib": round(anon, 1)})
    return result


def evaluate(out: Path, phases: list[dict[str, Any]], probe: list[tuple[float, float, int]],
             before: dict[str, Any], after: dict[str, Any], thresholds: dict[str, float],
             containers: dict[str, Any], connections: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    header, samples, hosts, procs = load_samples(out / "samples.jsonl")
    windows = {group: [p for p in phases if p["group"] == group]
               for group in ("idle", "light", "heavy", "check")}  # fmt: skip

    def span(group: str) -> dict[str, Any]:
        items = windows[group]
        return aggregate(samples, items[0]["start"], items[-1]["end"]) if items else {}

    idle, light, heavy = span("idle"), span("light"), span("heavy")
    run_start, run_end = phases[0]["start"], phases[-1]["end"]
    # One counter for each measured service, every one read: an OOM counter or restart count that
    # could not be read is None (unknown), never 0; OOMKilled is Docker's own true or false.
    kills: dict[str, list[Any]] = {service: [] for service in after}
    for s in samples:
        kills.setdefault(s["service"], []).append(s.get("oom_kill"))
    oom_events = {service: values[-1] - values[0] if values and all(_whole(v) for v in values) else None
                  for service, values in kills.items()}  # fmt: skip
    restarts = {service: after[service]["restarts"] - before[service]["restarts"]
                if _whole(after[service]["restarts"]) and _whole(before.get(service, {}).get("restarts")) else None
                for service in after}  # fmt: skip
    oom_killed = {service: v["oom_killed"] if isinstance(v["oom_killed"], bool) else None for service, v in after.items()}
    concurrent = next((p for p in phases if p["name"] == "heavy: concurrency"), None)
    times = sorted(ms for _, ms, status in probe if status == 200)
    failed_probes = sum(1 for _, _, status in probe if status != 200)
    p95 = times[int(0.95 * (len(times) - 1))] if times else None
    mlflow = next((p for p in phases if p["name"] == "check: MLflow tracking"), None)
    seen = telemetry(header, samples, hosts, procs, probe, run_start, run_end)
    unsound, _ = integrity(samples, phases, containers, connections)
    seen["problems"] += unsound
    seen["complete"] = not seen["problems"]
    idle_mib, budget, swap_mib = (thresholds["idle_mib"], thresholds["budget_mib"],
                                  thresholds["swap_mib"])  # fmt: skip

    criteria = {
        "P0 telemetry complete": seen["complete"],
        "P1 every workload passes": all(p["ok"] for p in phases if p["group"] != "check"),
        "P2 no OOM kill, no restart": all(v == 0 for v in [*oom_events.values(), *restarts.values()])
        and all(v is False for v in oom_killed.values()),
        f"P3 idle <= {idle_mib:.0f} MiB": bool(idle) and idle["memory"] <= idle_mib,
        f"P4 light <= {budget:.0f} MiB, no swap": bool(light) and light["memory"] <= budget
        and light["swap"] == 0,
        f"P5 heavy <= {budget:.0f} MiB, <= {swap_mib:.0f} MiB swap, <= 2x alone": bool(heavy)
        and heavy["memory"] <= budget and heavy["swap"] <= swap_mib and concurrent is not None
        and concurrent["ok"] and all(r <= 2 for r in concurrent.get("ratios", {}).values()),
        "P6 /health p95 < 500 ms": p95 is not None and p95 < 500 and failed_probes == 0,
        "P7 MLflow keeps this run's tracking": bool(mlflow and mlflow["ok"]),
    }
    return {
        "criteria": criteria, "passed": all(criteria.values()), "thresholds": thresholds,
        "telemetry": seen, "cgroup": header.get("cgroup", "?"),
        "idle": idle, "light": light, "heavy": heavy,
        "vm_memory": {group: host_memory(hosts, items[0]["start"], items[-1]["end"])
                      for group, items in windows.items() if items},
        "top_processes": top_processes(procs, run_start, run_end),
        "latency_by_phase": latency_by_phase(probe, phases),
        "oom_events": oom_events, "restarts": restarts, "oom_killed": oom_killed,
        "health": {"p95_ms": round(p95, 1) if p95 else None,
                   "max_ms": round(times[-1], 1) if times else None,
                   "probes": len(probe), "failed": failed_probes},
        "s3_emulator_peak_mib": max(((s["anon"] + s["shmem"]) / MIB for s in samples
                                     if s["service"] in OUTSIDE_BUDGET), default=0.0),
        "phases": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in p.items()}
                   for p in phases],
    }  # fmt: skip


def write_report(out: Path, report: dict[str, Any], label: str) -> None:
    t = report["thresholds"]
    config = report.get("configuration", {})
    lines = [f"# Memory benchmark: {label}", "",
             f"cgroup {report['cgroup']}; memory = process memory (anon + shmem) of {', '.join(APP_SERVICES)}; "
             f"budget {t['budget_mib']:.0f} MiB (idle {t['idle_mib']:.0f} MiB), swap {t['swap_mib']:.0f} MiB.", "",
             "| Criterion | Result |", "|---|---|"]  # fmt: skip
    lines += [f"| {name} | {'PASS' if ok else 'FAIL'} |" for name, ok in report["criteria"].items()]
    if report["telemetry"]["problems"]:
        lines += ["", f"Telemetry problems: {report['telemetry']['problems']}"]
    total = next((v.get("total_mib") for v in report["vm_memory"].values() if v), "?")
    lines += ["", f"Containers, and the Docker Desktop VM ({total} MiB) of the machine the benchmark ran on: "
              "the VM columns show this machine's headroom, not the target server's.", "",
              "| Window | Peak memory (MiB) | Peak working set (MiB) | Peak swap (MiB) | VM available, min (MiB) "
              "| VM swap used, max (MiB) | VM swapped in / out (MiB) | VM swap-in, max (pages/s) |",
              "|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for window in ("idle", "light", "heavy"):
        data, vm = report[window], report["vm_memory"].get(window, {})
        if data:
            lines.append(f"| {window} | {data['memory']} | {data['working_set']} | {data['swap']} | "
                         f"{vm.get('min_available_mib')} | {vm.get('max_swap_used_mib')} | "
                         f"{vm.get('swapped_in_mib', '?')} / {vm.get('swapped_out_mib', '?')} | "
                         f"{vm.get('max_swap_in_pages_per_second', '?')} |")  # fmt: skip
    concurrency = next((p for p in report["phases"] if p["name"] == "heavy: concurrency"), {})
    alone = next((p for p in report["phases"] if p["name"] == "heavy: four operations alone"), {})
    if concurrency.get("latency"):
        lines += ["", "Concurrency, seconds per operation (from the API and worker logs; active = "
                  "execution minus admission wait):", "",
                  "| Operation | End to end | Broker queue | Admission wait | Active | Active alone | Slots held |",
                  "|---|---|---|---|---|---|---|"]  # fmt: skip
        for name, b in concurrency["latency"].items():
            solo = alone.get("latency", {}).get(name, {}).get("active")
            lines.append(f"| {name} | {b['end_to_end']} | {b['broker_queue']} | {b['admission_wait']} | "
                         f"{b['active']} | {solo} | {b['slots']} ({b['held']} s) |")  # fmt: skip
    lines += ["", "Peak per container (MiB, process memory):", ""]
    for window in ("idle", "light", "heavy"):
        if report[window]:
            lines.append(f"- {window}: {report[window]['per_service']}")
    lines += ["", "Largest processes (MiB, anonymous memory, peak over the run):", ""]
    lines += [f"- {service}: {procs}" for service, procs in report["top_processes"].items()]
    if report.get("postgres_connections"):
        lines += ["", f"PostgreSQL client connections, peak (sampled every 5 s, this probe included): "
                  f"{report['postgres_connections']}"]  # fmt: skip
    lines += ["", f"/health over the run: {report['health']}",
              f"OOM events: {_notable(report['oom_events'], 0) or 'none'}; restarts: "
              f"{_notable(report['restarts'], 0) or 'none'}; OOMKilled: {_notable(report['oom_killed'], False) or 'none'}",
              f"S3 emulator peak (outside the budget): {report['s3_emulator_peak_mib']:.0f} MiB", "",
              "| Phase | Group | Result | Seconds | /health p95 (ms) | Detail |", "|---|---|---|---|---|---|"]  # fmt: skip
    for p in report["phases"]:
        latency = report["latency_by_phase"].get(p["name"], {})
        lines.append(f"| {p['name']} | {p['group']} | {'PASS' if p['ok'] else 'FAIL'} | "
                     f"{p['end'] - p['start']:.0f} | {latency.get('p95_ms')} | {str(p['detail'])[:150]} |")  # fmt: skip
    if config:
        docker_info = config["docker"]
        lines += ["", "Tested configuration:", "",
                  f"- Docker {docker_info.get('ServerVersion')}, {docker_info.get('OperatingSystem')}, "
                  f"kernel {docker_info.get('KernelVersion')}, {docker_info.get('Architecture')}, "
                  f"{docker_info.get('NCPU')} CPUs, {round((docker_info.get('MemTotal') or 0) / MIB)} MiB, "
                  f"cgroup v{docker_info.get('CgroupVersion')}",
                  f"- compose file sha256 {config['compose_file_sha256'][:16]}, benchmark sha256 "
                  f"{config['benchmark_sha256'][:16]}"]  # fmt: skip
        for service, c in config["containers"].items():
            lines.append(f"- {service}: {c['image']} ({c['image_id'][7:19]}), cpus {c['cpuset']}, "
                         f"limit {round((c['memory_limit'] or 0) / MIB)} MiB; {c['settings']}")  # fmt: skip
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- Commands --------------------------------------------------------------------------------


def cmd_up(args: argparse.Namespace) -> int:
    ensure_credentials()
    env = dict(os.environ)
    if args.enforce:
        for service, mib in ENFORCED_MEMORY.items():
            key = f"PRODLIKE_{service.upper()}"
            env[f"{key}_MEM"] = f"{mib}m"
            env[f"{key}_MEMSWAP"] = f"{mib + ENFORCED_SWAP.get(service, 0)}m"
        print(f"enforced limits (MiB): {ENFORCED_MEMORY} = {sum(ENFORCED_MEMORY.values())}, "
              f"swap {ENFORCED_SWAP}")  # fmt: skip
    compose("up", "-d", "--build", "--wait", env=env)
    print(compose("ps", "--format", "table {{.Service}}\t{{.Status}}"))
    return 0


def cmd_stop(_: argparse.Namespace) -> int:
    compose("stop")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if not ENV_FILE.exists():
        sys.exit("run `python scripts/memory_benchmark.py up` first")
    out = Path(args.out).resolve()
    if (out / "report.json").exists() or (out / "samples.jsonl").exists():
        print(f"{out} already holds results, which are kept: choose a new --out", file=sys.stderr)
        return 2
    data = out.parent / "inputs"  # generated once, shared by runs
    out.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    ids = container_ids()
    missing = [s for s in APP_SERVICES + OUTSIDE_BUDGET if s not in ids]
    if missing:
        print(f"not running: {missing}", file=sys.stderr)
        return 2
    measured = {s: ids[s] for s in APP_SERVICES + OUTSIDE_BUDGET}
    thresholds = {"idle_mib": args.idle_budget_mib, "budget_mib": args.budget_mib,
                  "swap_mib": args.swap_budget_mib}  # fmt: skip
    tested = configuration(measured, args)
    before = {s: inspect_state(cid) for s, cid in measured.items()}
    sampler, probe, phases = Sampler(out, measured), HealthProbe(), Phases()
    connections = ConnectionProbe()
    CREATED_RUNS.clear()
    since = time.time()
    sampler.start()
    probe.start()
    connections.start()
    heavy = Heavy(data)
    lease = capacity()["ADMISSION_LEASE_SECONDS"]
    if open_admissions(lease):  # a Redis without this server's admission state: the idle phase covers the pause
        print(f"admission state written: admissions open in {lease} s")
    try:
        idle_seconds = max(args.idle_seconds, lease + 1)
        phases.run("idle", "idle", lambda: (time.sleep(idle_seconds) or True, f"{idle_seconds} s", {}))
        phases.run("light: analysis smoke", "light", smoke, "smoke_agent_workflow.py")
        phases.run("light: ML smoke", "light", smoke, "smoke_ml_workflow.py")
        phases.run("light: jobs and cancellation smoke", "light", smoke, "smoke_jobs.py")
        if args.browser:
            phases.run("light: browser smoke", "light", browser, out)
        phases.run("light: 8 models, cached predictions", "light", prediction_cache)
        if not args.skip_heavy:
            phases.run("heavy: setup and inputs", "heavy", heavy.setup)
            phases.run("heavy: largest CSV upload", "heavy", heavy.upload_max, "max.csv")
            phases.run("heavy: query over the largest CSV", "heavy", heavy.query_max)
            phases.run("heavy: largest spreadsheet upload", "heavy", heavy.upload_max, "max.xlsx")
            phases.run("heavy: adversarial spreadsheets", "heavy", adversarial_spreadsheets,
                       heavy.token, data)  # fmt: skip
            phases.run("heavy: mixed-type spreadsheet at the upload limit", "heavy",
                       mixed_spreadsheet_at_the_limit, heavy.token, data)  # fmt: skip
            phases.run("heavy: upload of the 50k x 50 ML dataset", "heavy", heavy.upload_max, "max_ml.csv")
            phases.run("heavy: train on 50k rows x 50 features", "heavy", heavy.train_max)
            phases.run("heavy: four operations alone", "heavy", heavy.alone)
            phases.run("heavy: concurrency", "heavy", heavy.concurrent)
            if args.combined:
                phases.run("heavy: combined maximum", "heavy", combined_maximum, heavy, data)
        phases.run("check: MLflow tracking", "check", mlflow_check, list(CREATED_RUNS), since)
        time.sleep(3)  # the last samples
    finally:
        probe.stop_event.set()
        connections.stop_event.set()
        probe.join(timeout=15)
        connections.join(timeout=15)
        sampler.stop()
    after = {s: inspect_state(cid) for s, cid in measured.items()}
    now_running = container_ids()
    containers = {"at_start": measured, "at_end": {s: now_running.get(s) for s in measured}}
    # Includes the psql probe itself (1); the configured pools allow 21 (docs/database.md).
    connection_use = {"peak_total": connections.peak_total, "peak_per_database": connections.peaks,
                      "polls": connections.polls, "answered": connections.answered}  # fmt: skip
    (out / "phases.json").write_text(json.dumps(phases.items, indent=2), encoding="utf-8")
    report = evaluate(out, phases.items, probe.results, before, after, thresholds, containers,
                      connection_use)  # fmt: skip
    report["configuration"] = tested
    report["containers"] = containers
    report["postgres_connections"] = connection_use
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    write_report(out, report, args.label or out.name)
    print((out / "report.md").read_text(encoding="utf-8"))
    if not report["telemetry"]["complete"]:
        print(f"telemetry incomplete: {report['telemetry']['problems']}", file=sys.stderr)
        return 2  # the measurement itself is not trustworthy
    return 0 if report["passed"] else 1


def cmd_recheck(args: argparse.Namespace) -> int:
    """The integrity checks of a finished run, from its files. Nothing is written."""
    out = Path(args.out).resolve()
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    phases = json.loads((out / "phases.json").read_text(encoding="utf-8"))
    _, samples, _, _ = load_samples(out / "samples.jsonl")
    problems, unanswered = integrity(samples, phases, report.get("containers"),
                                     report.get("postgres_connections"))  # fmt: skip
    recorded = report.get("telemetry", {}).get("complete")
    p0 = "not recorded" if recorded is None else "PASS" if recorded else "FAIL"
    print(f"{out.name}: recorded verdict {'PASS' if report['passed'] else 'FAIL'}, P0 {p0} "
          "(unchanged; nothing written)")
    for problem in problems:
        print(f"  problem: {problem}")
    for question in unanswered:
        print(f"  not checkable: {question}")
    if not problems:
        print("  integrity checks: no problem found" + (" in what was recorded" if unanswered else ""))
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="start the production-like stack")
    up.add_argument("--enforce", action="store_true", help="per-container limits = the budget")
    up.set_defaults(func=cmd_up)
    run = sub.add_parser("run", help="sample memory while running the workloads")
    run.add_argument("--out", required=True)
    run.add_argument("--label", default="")
    run.add_argument("--idle-seconds", type=int, default=300)
    run.add_argument("--browser", action="store_true", help="also run the browser smoke test")
    run.add_argument("--skip-heavy", action="store_true")
    run.add_argument("--combined", action="store_true",
                     help="also every heavy step at its largest at once (the acceptance A1)")
    run.add_argument("--budget-mib", type=float, default=DEFAULT_BUDGET,
                     help="container memory for P4 and P5 (default: 1.5 GiB, a 2 GiB server)")
    run.add_argument("--idle-budget-mib", type=float, default=DEFAULT_IDLE_BUDGET)
    run.add_argument("--swap-budget-mib", type=float, default=DEFAULT_SWAP_BUDGET)
    run.set_defaults(func=cmd_run)
    stop = sub.add_parser("stop", help="stop the containers (volumes are kept)")
    stop.set_defaults(func=cmd_stop)
    recheck = sub.add_parser("recheck", help="the integrity checks of a finished run (reads only)")
    recheck.add_argument("--out", required=True)
    recheck.set_defaults(func=cmd_recheck)
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
