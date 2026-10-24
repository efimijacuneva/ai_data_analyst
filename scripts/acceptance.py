"""The 4 GiB production acceptance, A0-A9 (docs/testing.md, "4 GiB production acceptance").

Standard library only (Python 3.10+: python3.11 on the instance). The criteria were fixed
before any run; this harness measures them and never changes a threshold.

On the instance (through an SSM session), with the release running:

    python3.11 acceptance.py run --release /opt/ada/current --out /var/lib/ada/acceptance/<run>
    python3.11 acceptance.py drills --release /opt/ada/current --out <same folder>
    python3.11 acceptance.py browser --release /opt/ada/current --out <same folder>

The browser smoke runs on the instance after the measured run (a browser there would distort
the host's memory during it), in a Playwright container on the stack's edge network.

The operator's own steps (a reboot, a rollback, a restore of a backup downloaded from S3 with
the restore role) are recorded with:

    python3.11 acceptance.py record --release /opt/ada/current --out <folder> \\
        --item reboot|rollback|s3_restore --passed yes|no --detail "..."

Then, with every file in one folder:

    python3.11 acceptance.py evaluate --out <folder>   # acceptance.json, acceptance.md; exit 0 = all pass

`run` is the memory benchmark (scripts/memory_benchmark.py) pointed at the production stack:
the same sampler (host-level, read-only), probes and workloads, plus the combined maximum,
which must show every admission slot held at once. It also records the kernel's and Docker's
out-of-memory events, the API's 5xx answers and the admission events A8 names, from logs that
must have been read completely. `drills` repeats the Redis and API failure drills on the
production stack with the times that show the order of admissions and leases, and backs up,
verifies and restores there.

Evidence is bound together: `run` gives the run an id and records the release (its tag, its
image digests, and the images the containers run at the start and at the end), the capacity
settings as the release's settings file sets them and as the running api and worker run them
(`run` and `drills` refuse to start when those cannot be bound to the release), and the
SHA-256 of report.json and samples.jsonl; every later file carries the same run id and
release. `evaluate` trusts no "passed" it can check itself: it derives each criterion from
the recorded values, and anything missing, malformed or belonging to another run or release
fails its criterion, with the reason.
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memory_benchmark as mb  # noqa: E402

MIB = 1024 * 1024
# The fixed criteria (docs/testing.md). Never edited to make a run pass.
A3_MIN_AVAILABLE_MIB = 400
A4_MAX_SWAP_MIB = 512
A4_MAX_SWAP_IN_MIB_PER_SECOND = 4.0
A4_WINDOW_SECONDS = 10
A5_HEALTH_P95_MS = 500
A5_MAX_ACTIVE_RATIO = 2.0
A6_MAX_CONNECTIONS = 21 + 1  # the pools' 21, plus the probe's own connection
A8_FORBIDDEN = ("admission_revoked", "admission_stop_overdue", "isolated_step_not_stopped")
MANUAL_ITEMS = ("reboot", "rollback", "s3_restore")
REQUIRED_DRILLS = ("redis_cut_off", "redis_restart", "state_lost", "api_killed", "backup_off_server",
                   "restore_on_server")  # fmt: skip
REQUIRED_RATIOS = tuple(mb.Heavy.OPERATIONS)  # A5: each operation's active time under concurrency
# A1: the measured run, phase by phase, in this order and nothing else (memory_benchmark.cmd_run
# with combined=True, browser=False). A run that left one out is not the run the criteria define.
REQUIRED_PHASES = (
    ("idle", "idle"), ("light: analysis smoke", "light"), ("light: ML smoke", "light"),
    ("light: jobs and cancellation smoke", "light"), ("light: 8 models, cached predictions", "light"),
    ("heavy: setup and inputs", "heavy"), ("heavy: largest CSV upload", "heavy"),
    ("heavy: query over the largest CSV", "heavy"), ("heavy: largest spreadsheet upload", "heavy"),
    ("heavy: adversarial spreadsheets", "heavy"), ("heavy: mixed-type spreadsheet at the upload limit", "heavy"),
    ("heavy: upload of the 50k x 50 ML dataset", "heavy"), ("heavy: train on 50k rows x 50 features", "heavy"),
    ("heavy: four operations alone", "heavy"), ("heavy: concurrency", "heavy"), ("heavy: combined maximum", "heavy"),
    ("check: MLflow tracking", "check"),
)  # fmt: skip
SLOT_SETTINGS = {"upload": "ADMISSION_UPLOAD_SLOTS", "query": "ADMISSION_QUERY_SLOTS", "training": "ADMISSION_TRAINING_SLOTS"}
# What decides how many heavy steps and model loads run at once, and the lease the drills are timed
# against, with the application's own bounds (app/core/config.py). Each must be set in the release's
# settings file, and the running api and worker must run exactly those values.
CAPACITY_SETTINGS = {"ADMISSION_UPLOAD_SLOTS": (1, 64), "ADMISSION_QUERY_SLOTS": (1, 64),
                     "ADMISSION_TRAINING_SLOTS": (1, 64), "ML_MAX_MODEL_LOADS": (1, 16),
                     "ADMISSION_LEASE_SECONDS": (5, 600)}  # fmt: skip
RUNTIME_SERVICES = ("api", "worker")  # both admit heavy steps
RUNTIME_SOURCE = "app.core.config.get_settings() in the running container (docker exec); its image by docker inspect"
SETTINGS_SCRIPT = ("import json; from app.core.config import get_settings; s = get_settings(); "
                   f"print(json.dumps({{n: getattr(s, n.lower()) for n in {sorted(CAPACITY_SETTINGS)!r}}}))")  # fmt: skip
IMAGE_KEYS = {"ADA_BACKEND_IMAGE": "backend", "ADA_FRONTEND_IMAGE": "frontend", "ADA_MLFLOW_IMAGE": "mlflow"}
SERVICE_IMAGES = {"api": "ADA_BACKEND_IMAGE", "worker": "ADA_BACKEND_IMAGE", "frontend": "ADA_FRONTEND_IMAGE",
                  "mlflow": "ADA_MLFLOW_IMAGE"}  # fmt: skip
MEASURED_SERVICES = tuple(mb.APP_SERVICES)  # A2's counters: one for each, every one read
HOST_FIELDS = mb.HOST_COUNTERS  # every host sample must have each, as a non-negative integer
# Host telemetry (A0, A1, A3, A4): one series, ordered in time, covering the measured run (the
# first workload's start to the last one's end) and the windows the criteria rely on, their ends
# included: no stretch longer than this without a sample, and this many samples a second.
MAX_SAMPLE_GAP_SECONDS = 5
MIN_SAMPLES_PER_SECOND = 0.9
MIN_WINDOW_SAMPLES_PER_SECOND = 0.8  # within the combined maximum's every-slot window (at least 3)
MIN_HEAVY_ADMISSIONS = 10  # the heavy phases admit far more: fewer means the logs were not the run's
HOST_EVENTS_LOG = Path("/var/log/ada/host-events.log")  # host-events.sh (docker_oom, docker_die)
# The drills compare log times (the containers' clock) with Redis's times converted to the host's:
# the same kernel clock, read a moment apart.
CLOCK_TOLERANCE_SECONDS = 0.5
REPLACEMENT_WITHIN_SECONDS = 5  # a waiting job asks again at least every second (app/core/admission.py)
REDIS_CLI = ["sh", "-c", 'REDISCLI_AUTH="$(sed -n "s/^requirepass //p" /usr/local/etc/redis/redis.conf)" '
             'exec redis-cli "$@"', "redis-cli"]  # fmt: skip


# --- pointing the benchmark at the production stack -------------------------------------------


def _env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def configure(release: Path, run_dir: Path | None = None) -> dict[str, str]:
    """Set the benchmark's module settings for the release's production stack."""
    run_dir = run_dir or Path(os.environ.get("ADA_RUN_DIR", "/run/ada"))  # as compose.production.yml
    config = {**_env_file(run_dir / "config.env"), **_env_file(release / "release.env")}

    def compose(*args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        command = ["docker", "compose", "-p", "ada", "-f", str(release / "compose.production.yml"),
                   "--env-file", str(run_dir / "config.env"), "--env-file", str(release / "release.env"),
                   *args]  # fmt: skip
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", env=env)  # fmt: skip
        if check and result.returncode != 0:
            sys.exit(f"docker compose {' '.join(args)} failed:\n{result.stderr[-2000:]}")
        return result.stdout

    mb.compose = compose
    mb.PROJECT = "ada"
    mb.COMPOSE_FILE = release / "compose.production.yml"
    mb.ENV_FILE = run_dir / "config.env"
    mb.BASE = "http://127.0.0.1:8080"
    mb.API_PROBE = "http://127.0.0.1:8000"
    mb.OUTSIDE_BUDGET = []  # S3 is AWS S3 here
    mb.SAMPLER_IMAGE = config["ADA_BACKEND_IMAGE"]  # the release's own backend image, by digest
    mb.SAMPLER_CPUSET = None  # two vCPUs: nothing to pin it away from
    mb.PG_USER = "ada_admin"
    mb.REDIS_CLI = REDIS_CLI
    mb.BROWSER_NETWORK = "ada_edge"
    return config


def release_evidence(release: Path) -> dict[str, Any]:
    """The release this run measures: its tag and digests (release.env), and the images the
    containers actually run (docker inspect)."""
    env = _env_file(release / "release.env")
    running = {}
    for service in ("api", "worker", "frontend", "mlflow"):
        cid = mb.compose("ps", "-q", service, check=False).strip()
        image = subprocess.run(["docker", "inspect", "--format", "{{.Config.Image}}", cid], capture_output=True,
                               text=True).stdout.strip() if cid else ""  # fmt: skip
        running[service] = image
    return {"tag": env.get("ADA_IMAGE_TAG", ""),
            "images": {k: env.get(k, "") for k in ("ADA_BACKEND_IMAGE", "ADA_FRONTEND_IMAGE", "ADA_MLFLOW_IMAGE")},
            "host_digest": env.get("ADA_HOST_DIGEST", ""), "running": running}  # fmt: skip


def _release_problems(release: Any) -> list[str]:
    """What is missing or malformed in a release's recorded identity (empty: it is whole): its
    tag, its host bundle's digest, its three images pinned to digests under that tag, and the
    images the four long-running services actually ran."""
    if not isinstance(release, dict):
        return ["not recorded"]
    problems = []
    tag = release.get("tag")
    if not (isinstance(tag, str) and re.fullmatch(r"sha-[0-9a-f]{40}", tag)):
        problems.append(f"the tag is {tag!r}")
        tag = None
    host = release.get("host_digest")
    if not (isinstance(host, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", host)):
        problems.append(f"the host bundle's digest is {host!r}")
    images = release.get("images") if isinstance(release.get("images"), dict) else {}
    for key, repository in IMAGE_KEYS.items():
        image = images.get(key)
        pattern = rf"\S+/ai-data-analyst-{repository}:{tag}@sha256:[0-9a-f]{{64}}" if tag else None
        if not (isinstance(image, str) and pattern and re.fullmatch(pattern, image)):
            problems.append(f"{key} is not pinned to a digest under the tag: {image!r}")
    if set(images) != set(IMAGE_KEYS):
        problems.append(f"the images recorded are {sorted(images)}")
    running = release.get("running") if isinstance(release.get("running"), dict) else {}
    if set(running) != set(SERVICE_IMAGES):
        problems.append(f"the running images were recorded for {sorted(running)}")
    for service, key in SERVICE_IMAGES.items():
        if not running.get(service) or running.get(service) != images.get(key):
            problems.append(f"{service} ran {running.get(service)!r}, not the release's {key}")
    return problems


def _docker_json(*args: str) -> Any:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return json.loads(result.stdout) if result.returncode == 0 else None
    except json.JSONDecodeError:
        return None


def runtime_configuration(release: Path) -> dict[str, Any]:
    """The capacity settings as the release's settings file sets them, and as the running api and
    worker actually run them: each container's own effective settings (the application's
    get_settings(), in that container), its id, image reference, image id and that image's
    registry digests. Recorded as found: anything unreadable stays empty, and the check
    (_configuration_problems) refuses it."""
    settings_path = Path(_env_file(release / "release.env").get("ADA_SETTINGS_FILE", ""))
    declared = _env_file(settings_path) if settings_path.is_file() else {}
    found: dict[str, Any] = {
        "settings_file": {"path": str(settings_path),
                          "values": {n: int(declared[n]) if declared.get(n, "").isdigit() else declared.get(n)
                                     for n in sorted(CAPACITY_SETTINGS)}},
        "runtime": {}}  # fmt: skip
    for service in RUNTIME_SERVICES:
        entry: dict[str, Any] = {"container": "", "image": "", "image_id": "", "repo_digests": [],
                                 "source": RUNTIME_SOURCE, "settings": {}}  # fmt: skip
        cid = mb.compose("ps", "-q", service, check=False).strip()
        inspected = _docker_json("inspect", cid) if cid else None
        if isinstance(inspected, list) and inspected and isinstance(inspected[0], dict):
            data = inspected[0]
            entry.update(container=data.get("Id", ""), image=(data.get("Config") or {}).get("Image", ""),
                         image_id=data.get("Image", ""))  # fmt: skip
            digests = _docker_json("image", "inspect", "--format", "{{json .RepoDigests}}", entry["image_id"])
            entry["repo_digests"] = digests if isinstance(digests, list) else []
            settings = _docker_json("exec", entry["container"], "python", "-c", SETTINGS_SCRIPT)
            entry["settings"] = settings if isinstance(settings, dict) else {}
        found["runtime"][service] = entry
    return found


def _setting_problem(name: str, value: Any) -> str | None:
    low, high = CAPACITY_SETTINGS[name]
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return None
    return f"{name} is {value!r}, not a whole number from {low} to {high}"


def _configuration_problems(configuration: Any, release: Any) -> tuple[dict[str, int] | None, list[str]]:
    """The capacity the release runs with, and why it cannot be told (empty: it can): every capacity
    setting set in the release's settings file within the application's bounds, and the running
    api and worker each running exactly those values, from the release's backend image (the
    reference release.env pins, that image's registry digest, the same image in both)."""
    if not isinstance(configuration, dict):
        return None, ["not recorded"]
    problems: list[str] = []
    settings_file = configuration.get("settings_file")
    declared = settings_file.get("values") if isinstance(settings_file, dict) else None
    if not isinstance(declared, dict) or set(declared) != set(CAPACITY_SETTINGS):
        problems.append(f"the settings file's capacity settings were not recorded ({declared!r})")
        declared = {}
    for name in sorted(CAPACITY_SETTINGS):
        problem = _setting_problem(name, declared.get(name))
        if problem:
            problems.append(f"the release's settings file: {problem}")
    image = ((release or {}).get("images") or {}).get("ADA_BACKEND_IMAGE") if isinstance(release, dict) else None
    pinned = (f"{image.split('@')[0].rsplit(':', 1)[0]}@{image.split('@')[1]}"
              if isinstance(image, str) and image.count("@") == 1 else None)  # fmt: skip
    runtime = configuration.get("runtime")
    if not isinstance(runtime, dict) or set(runtime) != set(RUNTIME_SERVICES):
        return None, [*problems, f"the running services' settings were recorded for {sorted(runtime or {})!r}, "
                                 f"not {list(RUNTIME_SERVICES)}"]  # fmt: skip
    for service in RUNTIME_SERVICES:
        entry = runtime[service]
        if not isinstance(entry, dict):
            problems.append(f"{service}: not recorded")
            continue
        if not (isinstance(entry.get("container"), str) and re.fullmatch(r"[0-9a-f]{64}", entry["container"])):
            problems.append(f"{service}: no running container was found ({entry.get('container')!r})")
        if not (isinstance(entry.get("image_id"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", entry["image_id"])):
            problems.append(f"{service}: its image id is {entry.get('image_id')!r}")
        if image is None or entry.get("image") != image:
            problems.append(f"{service} runs {entry.get('image')!r}, not the release's backend image")
        digests = entry.get("repo_digests")
        if pinned is None or not isinstance(digests, list) or pinned not in digests:
            problems.append(f"{service}'s image is not the release's by its registry digest ({digests!r})")
        if not (isinstance(entry.get("source"), str) and entry["source"].strip()):
            problems.append(f"{service}: the settings' source was not recorded")
        settings = entry.get("settings")
        if not isinstance(settings, dict) or set(settings) != set(CAPACITY_SETTINGS):
            problems.append(f"{service}: its running settings were not read ({settings!r})")
            continue
        for name in sorted(CAPACITY_SETTINGS):
            problem = _setting_problem(name, settings[name])
            if problem:
                problems.append(f"{service}: {problem}")
            elif settings[name] != declared.get(name):
                problems.append(f"{service} runs {name}={settings[name]}, the release's settings file sets "
                                f"{declared.get(name)!r}")  # fmt: skip
    entries = [runtime[s] for s in RUNTIME_SERVICES if isinstance(runtime[s], dict)]
    if len({str(e.get("image_id")) for e in entries}) > 1:
        problems.append("the api and the worker run different images")
    return (None if problems else {n: declared[n] for n in CAPACITY_SETTINGS}), problems


def _runtime_identity(configuration: Any) -> Any:
    """What must stay the same between the measured run and the drills: each service's image and
    running settings (a container restarted by a drill keeps them)."""
    if not isinstance(configuration, dict) or not isinstance(configuration.get("runtime"), dict):
        return None
    return {service: {k: v for k, v in entry.items() if k != "container"} if isinstance(entry, dict) else entry
            for service, entry in configuration["runtime"].items()}  # fmt: skip


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _bound(out: Path, release: Path) -> dict[str, Any]:
    """The run id and release every later file carries (refused without a measured run)."""
    path = out / "acceptance-run.json"
    if not path.exists():
        sys.exit(f"no measured run in {out}: `acceptance.py run` first")
    run = json.loads(path.read_text(encoding="utf-8"))
    return {"run_id": run.get("run_id"), "release": release_evidence(release)}


def host_events(since: float) -> dict[str, Any]:
    """The kernel's out-of-memory kills and Docker's container events since ``since``."""
    kernel = subprocess.run(["journalctl", "-k", "--since", f"@{int(since)}", "-o", "cat", "--no-pager"],
                            capture_output=True, text=True)  # fmt: skip
    oom_lines = [line for line in kernel.stdout.splitlines()
                 if any(word in line.lower() for word in ("out of memory", "oom-kill", "oom_reaper"))]  # fmt: skip
    events: list[str] = []
    log = HOST_EVENTS_LOG
    readable = log.exists()
    if readable:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            stamp = line.split(" ", 1)[0]
            try:
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if when >= since and (" docker_oom " in line or " docker_die " in line):
                events.append(line)
    return {"kernel_readable": kernel.returncode == 0, "kernel_oom": oom_lines, "docker_events": events,
            "host_events_readable": readable}  # fmt: skip


def capacity_or_refuse(release: Path, evidence: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """The runtime configuration, and the capacity it gives; refused before anything runs when a
    setting is missing, outside the application's bounds, or not the same in the settings file,
    the api and the worker, or when they do not run the release's backend image."""
    configuration = runtime_configuration(release)
    capacity, problems = _configuration_problems(configuration, evidence)
    if capacity is None:
        sys.exit("refused before anything ran: the runtime configuration cannot be bound to the release:\n  - "
                 + "\n  - ".join(problems))  # fmt: skip
    return configuration, capacity


def cmd_run(args: argparse.Namespace) -> int:
    release = Path(args.release).resolve()
    configure(release)
    out = Path(args.out)
    run_id = uuid.uuid4().hex
    at_start = release_evidence(release)
    configuration, capacity = capacity_or_refuse(release, at_start)
    mb.capacity = lambda: dict(capacity)  # the combined maximum fills exactly what the release runs with
    since = time.time()
    bench = argparse.Namespace(out=args.out, label=args.label or Path(args.out).name, idle_seconds=args.idle_seconds,
                               browser=False, skip_heavy=False, combined=True, budget_mib=mb.DEFAULT_BUDGET,
                               idle_budget_mib=mb.DEFAULT_IDLE_BUDGET, swap_budget_mib=mb.DEFAULT_SWAP_BUDGET)  # fmt: skip
    code = mb.cmd_run(bench)  # P0-P7 are the local criteria: recorded, not the verdict here
    until = time.time()
    logs = mb.log_events(since, ("api", "worker"))
    records = logs["records"]

    extra = {
        "run_id": run_id, "since": since, "until": until, "benchmark_exit": code, **host_events(since),
        "release": at_start, "release_at_end": release_evidence(release),
        # The capacity settings as declared and as the api and worker ran them, at both ends.
        "configuration": configuration, "configuration_at_end": runtime_configuration(release),
        "files": {name: _sha256(out / name) for name in ("report.json", "samples.jsonl") if (out / name).exists()},
        "logs": {"ok": logs["ok"], "records": len(records), "malformed": logs["malformed"],
                 "other_lines": logs["other_lines"]},
        "http_5xx": [{"status": r.get("status_code"), "path": r.get("path"), "time": r.get("timestamp"),
                      "request_id": r.get("request_id")}
                     for r in records if r.get("message") == "request_completed"
                     and isinstance(r.get("status_code"), int) and r["status_code"] >= 500],
        "admission_events": {name: sum(1 for r in records if r.get("message") == name) for name in A8_FORBIDDEN},
        "admissions_granted": sum(1 for r in records if r.get("message") == "admission_granted"),
        # SERVER_BUSY answers the benchmark provoked on purpose, by request id, with the code it got.
        "provoked_busy": dict(getattr(mb, "PROVOKED_BUSY", {})),
        "answer_bytes": [r.get("answer_bytes") for r in records if r.get("message") == "isolated_answer_received"],
    }  # fmt: skip
    (out / "acceptance-run.json").write_text(json.dumps(extra, indent=2), encoding="utf-8")
    print(f"measured run {run_id} recorded in {args.out}; next: drills, browser, record, evaluate")
    return 0


# --- A9: the drills on the production stack ------------------------------------------------------

FEATURES = [f"n{i}" for i in range(40)] + [f"t{i}" for i in range(10)]
PLAN = {"task_type": "classification", "target_column": "label", "feature_columns": FEATURES}


def _redis(*args: str) -> str:
    return mb.compose("exec", "-T", "redis", *REDIS_CLI, *args, check=False).strip()


def _state(service: str) -> str:
    return mb.compose("ps", "-a", "--format", "{{.State}} {{.Health}}", service, check=False).strip()


def _lease_state(kind: str) -> dict[str, Any]:
    """A kind's admission hash as Redis holds it: each holder's lease expiry and when admissions
    reopen, converted from Redis's clock to this host's (read around one TIME call)."""
    before = time.time()
    fields = _redis("HGETALL", f"ada:admission:v2:{kind}").splitlines()
    now = _redis("TIME").split()
    after = time.time()
    try:
        offset = (before + after) / 2 - (int(now[0]) + int(now[1]) / 1e6)
        pairs = dict(zip(fields[::2], fields[1::2], strict=True))
        return {"read": True, "holders": [float(v) + offset for k, v in pairs.items() if k.startswith("t:")],
                "opens": float(pairs["opens"]) + offset if "opens" in pairs else None}  # fmt: skip
    except (ValueError, IndexError):
        return {"read": False}


def _wait_healthy(service: str, seconds: float = 180) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _state(service) == "running healthy":
            return True
        time.sleep(2)
    return False


def _wait_open(lease: int, seconds: float = 120) -> float:
    started = time.time()
    mb.open_admissions(lease)
    while time.time() - started < seconds:
        run_id = next((line.split(":", 1)[1].strip() for line in _redis("INFO", "server").splitlines()
                       if line.startswith("run_id:")), "")  # fmt: skip
        now_parts = _redis("TIME").split()
        now = int(now_parts[0]) + int(now_parts[1]) / 1e6 if len(now_parts) == 2 else 0.0
        states = []
        for kind in ("training", "upload", "query"):
            fields = _redis("HGETALL", f"ada:admission:v2:{kind}").splitlines()
            states.append(dict(zip(fields[::2], fields[1::2], strict=False)))
        if all(s.get("server") == run_id and float(s.get("opens", "inf")) <= now for s in states):
            return round(time.time() - started, 1)
        time.sleep(1)
    return -1.0


class _Logs:
    """The API's and worker's records since a moment; a log that could not be read is
    remembered (the drill's evidence is then incomplete)."""

    def __init__(self) -> None:
        self.complete = True

    def events(self, since: float, key: str, *names: str) -> list[dict[str, Any]]:
        read = mb.log_events(since - 1, ("api", "worker"))
        self.complete = self.complete and read["ok"] and not read["malformed"]
        return [r for r in read["records"] if (r.get("request_id") == key or r.get("job_id") == key)
                and r.get("message") in names]  # fmt: skip


def _at(records: list[dict[str, Any]]) -> list[float]:
    return [mb._epoch(r["timestamp"]) for r in records if "timestamp" in r]


class _Training(threading.Thread):
    def __init__(self, token: str, dataset: str, request_id: str) -> None:
        super().__init__(daemon=True)
        self.token, self.dataset, self.request_id = token, dataset, request_id
        self.status: int | None = None
        self.ended = 0.0

    def run(self) -> None:
        try:
            self.status, _ = mb.request("POST", f"/api/v1/datasets/{self.dataset}/models", self.token,
                                        {"plan": PLAN}, timeout=600, request_id=self.request_id)  # fmt: skip
        except Exception:  # the API died under it (the crash drill)
            self.status = -1
        self.ended = time.time()


def _granted(logs: _Logs, since: float, request_id: str, seconds: float = 120) -> float | None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        found = _at(logs.events(since, request_id, "admission_granted"))
        if found:
            return found[0]
        time.sleep(0.5)
    return None


def drills(data: Path, release: Path, capacity: dict[str, int]) -> dict[str, Any]:
    """The Redis and API drills of docs/security.md section 7, on the production stack, each with
    the times that show the order of grants, revocations, stops and replacements, timed against
    the lease the release runs with (its validated runtime configuration)."""
    lease = capacity["ADMISSION_LEASE_SECONDS"]
    found: dict[str, Any] = {"lease_seconds": lease, "configuration": runtime_configuration(release),
                             "reopened_at_start_s": _wait_open(lease)}  # fmt: skip
    token = mb.account("acceptance-drills")
    status, body = mb.upload(token, mb.make_max_ml_csv(data / "max_ml.csv"))
    if status != 201:
        return {**found, "error": f"upload HTTP {status}"}
    dataset = body["dataset"]["id"]
    status, body = mb.upload(token, mb.SAMPLE_DATA / "churn.csv")
    churn = body["dataset"]["id"] if status == 201 else ""

    def ml_job() -> str:
        status, job = mb.request("POST", f"/api/v1/datasets/{churn}/jobs", token,
                                 {"job_type": "ml", "question": "predict churn"})  # fmt: skip
        return job["id"] if status == 202 else ""

    def job_grant(logs: _Logs, since: float, job: str) -> float | None:
        times = _at(logs.events(since, job, "admission_granted")) if job else []
        return times[0] if times else None

    # Redis stopped during a training: the step stops before its lease can run out; 503.
    logs = _Logs()
    since = time.time()
    training = _Training(token, dataset, "a9-cutoff")
    training.start()
    granted = _granted(logs, since, "a9-cutoff")
    time.sleep(3)
    stopped_redis = time.time()
    mb.compose("stop", "redis")
    training.join(120)
    revoked = _at(logs.events(since, "a9-cutoff", "admission_revoked"))
    step_stopped = logs.events(since, "a9-cutoff", "admission_step_stopped")
    mb.compose("start", "redis")
    found["redis_cut_off"] = {"status": training.status, "granted": granted, "redis_stopped": stopped_redis,
                              "revoked": revoked, "step_stopped": _at(step_stopped),
                              "seconds_to_spare": [r.get("seconds_to_spare") for r in step_stopped],
                              "logs_complete": logs.complete, "healthy_again": _wait_healthy("redis"),
                              "reopened_s": _wait_open(lease)}  # fmt: skip

    # Redis restarted during a training: the surviving lease is kept; the next grant waits for
    # the training to end.
    logs = _Logs()
    since = time.time()
    training = _Training(token, dataset, "a9-restart")
    training.start()
    granted = _granted(logs, since, "a9-restart")
    time.sleep(3)
    restarted = time.time()
    mb.compose("restart", "redis")
    _wait_healthy("redis")
    job = ml_job()
    training.join(300)
    finished = mb.wait_job(token, job, timeout=300) if job else {}
    released = _at(logs.events(since, "a9-restart", "admission_released"))
    reopened = _lease_state("training")  # the pause the restarted Redis started: when it ended
    found["redis_restart"] = {"training_status": training.status, "granted": granted, "redis_restarted": restarted,
                              "reopens_at": reopened.get("opens"), "lease_state_read": reopened.get("read"),
                              "training_released": released[0] if released else None,
                              "training_revoked": _at(logs.events(since, "a9-restart", "admission_revoked")),
                              "job_status": finished.get("status"), "job_granted": job_grant(logs, since, job),
                              "logs_complete": logs.complete, "reopened_s": _wait_open(lease)}  # fmt: skip

    # The admission state lost during a training: revoked as lost and stopped; the next grant
    # comes after the stop and after the pause of one lease.
    logs = _Logs()
    since = time.time()
    training = _Training(token, dataset, "a9-lost")
    training.start()
    granted = _granted(logs, since, "a9-lost")
    time.sleep(3)
    deleted = time.time()
    _redis("DEL", "ada:admission:v2:training", "ada:admission:v2:upload", "ada:admission:v2:query")
    job = ml_job()
    training.join(120)
    finished = mb.wait_job(token, job, timeout=300) if job else {}
    lost = [r for r in logs.events(since, "a9-lost", "admission_revoked") if r.get("reason") == "lost"]
    reopened = _lease_state("training")  # the pause the lost state started: when it ended
    found["state_lost"] = {"training_status": training.status, "granted": granted, "state_deleted": deleted,
                           "reopens_at": reopened.get("opens"), "lease_state_read": reopened.get("read"),
                           "revoked_lost": _at(lost),
                           "step_stopped": _at(logs.events(since, "a9-lost", "admission_step_stopped")),
                           "job_status": finished.get("status"), "job_granted": job_grant(logs, since, job),
                           "logs_complete": logs.complete, "reopened_s": _wait_open(lease)}  # fmt: skip

    # The API killed during a training: the container and its child are gone (Docker reports it
    # exited); the waiting job is granted only once the dead holder's lease ran out.
    logs = _Logs()
    since = time.time()
    training = _Training(token, dataset, "a9-crash")
    training.start()
    granted = _granted(logs, since, "a9-crash")
    job = ml_job()
    time.sleep(3)
    killed = time.time()
    mb.compose("kill", "-s", "SIGKILL", "api")
    time.sleep(0.5)  # a renewal already on its way has landed; nothing renews the lease after this
    dead = _lease_state("training")
    exited_after = None
    for _ in range(40):
        if _state("api").startswith("exited"):
            exited_after = round(time.time() - killed, 1)
            break
        time.sleep(0.25)
    training.join(60)
    mb.compose("start", "api")
    healthy = _wait_healthy("api")
    finished = mb.wait_job(token, job, timeout=300) if job else {}
    found["api_killed"] = {"granted": granted, "api_killed": killed, "api_exited_after_s": exited_after,
                           "lease_state_read": dead.get("read"), "lease_holders_after_kill": dead.get("holders"),
                           "training_status": training.status, "api_healthy_again": healthy,
                           "job_status": finished.get("status"), "job_granted": job_grant(logs, since, job),
                           "logs_complete": logs.complete}  # fmt: skip

    # Backup, restore drill and upload (ada-backup.sh), then a restore into a new database here.
    backup = subprocess.run(["sh", str(release / "bin" / "ada-backup.sh")], capture_output=True, text=True)
    found["backup_off_server"] = {"exit": backup.returncode, "detail": backup.stderr.strip()[-300:]}
    names = [word for word in backup.stderr.split() if word.startswith("ada-") and word.count("-") == 2]
    if names:
        restored = mb.compose("exec", "-T", "-u", "postgres", "postgres", "sh", "/scripts/restore.sh",
                              f"/backups/{names[-1]}.dump", f"ada_acceptance_{int(time.time())}", "app",
                              check=False)  # fmt: skip
        found["restore_on_server"] = {"restored": "restored" in restored, "detail": restored.strip()[-200:]}
    else:
        found["restore_on_server"] = {"restored": False, "detail": "no backup name reported"}
    return found


def cmd_drills(args: argparse.Namespace) -> int:
    release = Path(args.release).resolve()
    configure(release)
    out = Path(args.out)
    bound = _bound(out, release)
    _, capacity = capacity_or_refuse(release, bound["release"])
    result = {**bound, **drills(out.parent / "inputs", release, capacity)}
    (out / "acceptance-drills.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


def cmd_browser(args: argparse.Namespace) -> int:
    release = Path(args.release).resolve()
    configure(release)
    out = Path(args.out)
    bound = _bound(out, release)
    (out / "e2e").mkdir(exist_ok=True)
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", args.network, "-e", f"BASE_URL={args.base_url}",
         "-v", f"{(mb.ROOT / 'frontend' / 'e2e').as_posix()}:/e2e:ro",
         "-v", f"{mb.SAMPLE_DATA.as_posix()}:/sample_data:ro", "-v", f"{(out / 'e2e').as_posix()}:/out",
         "mcr.microsoft.com/playwright:v1.63.0-noble", "sh", "-c",
         "cd /tmp && npm i -s playwright@1.63.0 && node /e2e/smoke.mjs"],
        capture_output=True, text=True,
    )  # fmt: skip
    tail = [line for line in result.stdout.splitlines() if "RESULT" in line or "[FAIL]" in line]
    record = {**bound, "exit": result.returncode, "result_line": next((t for t in tail if "RESULT" in t), ""),
              "detail": " | ".join(tail)[-500:], "base_url": args.base_url, "time": time.time()}  # fmt: skip
    (out / "acceptance-browser.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(json.dumps(record))
    return 0 if result.returncode == 0 else 1


def cmd_record(args: argparse.Namespace) -> int:
    out = Path(args.out)
    release = Path(args.release).resolve()
    configure(release)
    bound = _bound(out, release)
    path = out / "acceptance-manual.json"
    manual = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    manual[args.item] = {**bound, "passed": args.passed == "yes", "detail": args.detail, "time": time.time()}
    path.write_text(json.dumps(manual, indent=2), encoding="utf-8")
    return 0


# --- evaluation (pure: tested with recorded and corrupted evidence) -------------------------------


def _number(value: Any) -> bool:
    """A finite number: JSON's NaN and Infinity are not, nor is a boolean."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _count(value: Any) -> bool:
    """A non-negative whole number (a boolean is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _ordered(*values: Any) -> bool:
    return all(_number(v) for v in values) and all(a < b for a, b in zip(values, values[1:], strict=False))


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else None


def _shown(value: Any) -> str:
    return json.dumps(value, default=str)[:80]


def _manifest(phases: Any, since: Any, until: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The workload manifest, checked entry by entry before anything is read from it: the phases
    by name, and what is wrong with it (empty: it is the required one). Every entry is a phase of
    REQUIRED_PHASES, each exactly once and in that order, in its group, passed, timed with finite
    times inside the run, and after the one before it (they run one after another). A malformed
    entry is reported, never skipped."""
    expected = [name for name, _ in REQUIRED_PHASES]
    groups = dict(REQUIRED_PHASES)
    if not isinstance(phases, list):
        return {}, [f"the workload manifest is {_shown(phases)}, not a list of phases"]
    timed = _number(since) and _number(until)
    problems: list[str] = []
    names: list[str] = []
    by_name: dict[str, dict[str, Any]] = {}
    previous: tuple[str, float] | None = None
    for index, phase in enumerate(phases):
        if not isinstance(phase, dict):
            problems.append(f"workload entry {index} is {_shown(phase)}, not a phase")
            continue
        name = phase.get("name")
        if not isinstance(name, str) or name not in groups:
            problems.append(f"workload entry {index}: unexpected phase {_shown(name)}")
            continue
        names.append(name)
        by_name.setdefault(name, phase)
        if phase.get("group") != groups[name]:
            problems.append(f"{name}: not in the {groups[name]} group")
        if phase.get("ok") is not True:
            problems.append(f"workload failed: {name}" if phase.get("ok") is False
                            else f"{name}: its result is {_shown(phase.get('ok'))}, not true or false")  # fmt: skip
        start, end = phase.get("start"), phase.get("end")
        if not (timed and _number(start) and _number(end) and since <= start <= end <= until):
            problems.append(f"{name}: not timed within the run")
            continue
        if previous is not None and start < previous[1]:
            problems.append(f"{name}: starts before {previous[0]} ended (the workloads run one after another)")
        previous = (name, end)
    if names != expected or len(phases) != len(expected):
        repeated = sorted({n for n in names if names.count(n) > 1})
        missing = [n for n in expected if n not in names]
        problems.append(f"the workload manifest is not the required one ({len(phases)} entries for {len(expected)} "
                        f"phases): missing {missing}, repeated {repeated}"
                        + ("" if missing or repeated or len(phases) != len(expected) else ", out of order"))  # fmt: skip
    return by_name, problems


def _host_series(hosts: Any, since: Any, until: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """The host samples as one series, and why it is not valid evidence (empty: it is). Every
    sample is an object with a finite timestamp later than the one before it (none repeated, none
    going back) inside the run; every counter a non-negative whole number, the available memory
    within the total, the free swap within the swap, and the swap counters (cumulative since
    boot) never going backwards. One invalid sample makes the series invalid: none is skipped."""
    if not isinstance(hosts, list):
        return [], ["the host samples were not read"]
    if not hosts:
        return [], ["no host samples"]
    timed = _number(since) and _number(until)
    series: list[dict[str, Any]] = []
    untimed = outside = uncounted = contradicting = repeated = 0
    disorder = backwards = ""
    latest: float | None = None
    last: dict[str, Any] | None = None
    for sample in hosts:
        if not isinstance(sample, dict) or not _number(sample.get("t")):
            untimed += 1
            continue
        t = sample["t"]
        if latest is not None and t <= latest:
            repeated += 1
            disorder = disorder or f"{t} after {latest}"
        latest = t if latest is None else max(latest, t)
        if not (timed and since <= t <= until):
            outside += 1
        if not all(_count(sample.get(field)) for field in HOST_FIELDS):
            uncounted += 1
            continue
        if sample["available"] > sample["total"] or sample["swap_free"] > sample["swap_total"]:
            contradicting += 1
        if last is not None and (sample["swap_in_pages"] < last["swap_in_pages"]
                                 or sample["swap_out_pages"] < last["swap_out_pages"]):  # fmt: skip
            backwards = backwards or f"t={t}"
        last = sample
        series.append(sample)
    problems = [message for count, message in (
        (untimed, f"{untimed} host samples without a valid timestamp (a finite number of seconds)"),
        (repeated, f"{repeated} host samples repeat or go back in time (the first: {disorder}): not one series"),
        (outside, f"{outside} host samples outside the run"),
        (uncounted, f"{uncounted} host samples lack memory or swap counters as non-negative whole numbers "
                    "(unreadable /proc/meminfo or /proc/vmstat)"),
        (contradicting, f"{contradicting} host samples whose counters contradict each other (more available than "
                        "the total, or more free swap than swap)"),
        (bool(backwards), f"the swap counters went backwards at {backwards} (a reset, or another host's counters)"),
    ) if count]  # fmt: skip
    return series, problems


def _coverage(times: list[float], start: float, end: float, per_second: float, minimum: int = 1) -> str | None:
    """Why the samples do not cover [start, end] (None: they do): a stretch longer than
    MAX_SAMPLE_GAP_SECONDS without a sample, the interval's own ends included, or fewer samples
    than per_second a second."""
    inside = [t for t in times if start <= t <= end]
    edges = [start, *inside, end]
    gap = max(b - a for a, b in zip(edges, edges[1:], strict=False))
    needed = max(minimum, per_second * (end - start))
    if gap > MAX_SAMPLE_GAP_SECONDS or len(inside) < needed:
        return (f"{len(inside)} samples in {end - start:.1f} s (at least {math.ceil(needed)}), the longest stretch "
                f"without one {gap:.1f} s (at most {MAX_SAMPLE_GAP_SECONDS})")  # fmt: skip
    return None


def _swap_in_rate(series: list[dict[str, Any]], window: int = A4_WINDOW_SECONDS) -> float | None:
    """The largest swap-in rate (MiB/s) between two valid samples window/2 to window seconds apart;
    None when no such pair exists: no rate was measured, which is never "no swapping"."""
    worst: float | None = None
    start = 0
    for end in range(len(series)):
        while series[end]["t"] - series[start]["t"] > window:
            start += 1
        span = series[end]["t"] - series[start]["t"]
        if span >= window / 2:
            rate = (series[end]["swap_in_pages"] - series[start]["swap_in_pages"]) * 4096 / MIB / span
            worst = rate if worst is None else max(worst, rate)
    return None if worst is None else round(worst, 2)


def _counter_problems(report: dict[str, Any]) -> list[str]:
    """A2's counters in their exact schema (empty: they are): out-of-memory kills and restarts a
    non-negative count, and Docker's OOMKilled true or false, for each measured service. One
    missing, null, unread or of another type is unknown, never zero."""
    problems = []
    for key in ("oom_events", "restarts"):
        value = report.get(key)
        if not (isinstance(value, dict) and set(value) == set(MEASURED_SERVICES) and all(map(_count, value.values()))):
            problems.append(f"{key} not recorded as a count for each of {list(MEASURED_SERVICES)}: {_shown(value)}")
    killed = report.get("oom_killed")
    if not (isinstance(killed, dict) and set(killed) == set(MEASURED_SERVICES)
            and all(isinstance(v, bool) for v in killed.values())):  # fmt: skip
        problems.append(f"oom_killed not recorded as true or false for each of {list(MEASURED_SERVICES)}: {_shown(killed)}")
    return problems


def _drill_problems(name: str, d: dict[str, Any], lease: float) -> list[str]:
    """Why a drill's own times do not show what it must (empty: they do)."""
    timed = ("redis_cut_off", "redis_restart", "state_lost", "api_killed")
    if name in timed and d.get("logs_complete") is not True:
        return ["its logs were not read completely"]
    problems: list[str] = []
    if name == "redis_cut_off":
        if d.get("status") != 503:
            problems.append(f"the training answered {d.get('status')}, not 503")
        if not _ordered(d.get("granted"), d.get("redis_stopped"), _first(d.get("step_stopped"))):
            problems.append("no grant, Redis stop and step stop in that order")
        spare = d.get("seconds_to_spare")
        if not (isinstance(spare, list) and spare and all(_number(s) and s >= 0 for s in spare)):
            problems.append("the step was not shown stopped before its lease ran out")
        if d.get("healthy_again") is not True:
            problems.append("Redis did not come back healthy")
    elif name == "redis_restart":
        if d.get("training_status") != 201:
            problems.append(f"the training answered {d.get('training_status')}")
        if d.get("training_revoked") != []:
            problems.append(f"the surviving lease was revoked (or its revocations not recorded: {_shown(d.get('training_revoked'))})")
        if d.get("job_status") != "succeeded":
            problems.append(f"the waiting job ended {d.get('job_status')}")
        if not _ordered(d.get("granted"), d.get("redis_restarted")):
            problems.append("the training was not holding its slot when Redis restarted")
        job, released, restarted = d.get("job_granted"), d.get("training_released"), d.get("redis_restarted")
        if not (_number(job) and _number(released) and _number(restarted) and job >= released - 1 and job > restarted):
            problems.append("the waiting job was not granted after the training released its slot")
        reopens = d.get("reopens_at")
        if not (d.get("lease_state_read") is True and _number(reopens) and _number(restarted) and reopens > restarted):
            problems.append("no record of when admissions reopened after the restart (Redis's own pause)")
        elif not (_number(job) and job >= reopens - CLOCK_TOLERANCE_SECONDS):
            problems.append(f"the waiting job was granted {reopens - job:.1f} s before admissions reopened")
    elif name == "state_lost":
        if d.get("training_status") != 503:
            problems.append(f"the training answered {d.get('training_status')}")
        revoked, stopped = _first(d.get("revoked_lost")), _first(d.get("step_stopped"))
        if not (_ordered(d.get("granted"), d.get("state_deleted"), revoked) and _ordered(revoked, stopped)):
            problems.append("no grant, deletion, revocation as lost and step stop in that order")
        if d.get("job_status") != "succeeded":
            problems.append(f"the waiting job ended {d.get('job_status')}")
        job, deleted, reopens = d.get("job_granted"), d.get("state_deleted"), d.get("reopens_at")
        if not (_number(job) and _number(stopped) and job > stopped):
            problems.append("the waiting job was granted before the step stopped")
        if not (d.get("lease_state_read") is True and _number(reopens) and _number(deleted) and reopens > deleted):
            problems.append("no record of when admissions reopened after the state was lost (the pause)")
        elif not (_number(job) and job >= reopens - CLOCK_TOLERANCE_SECONDS):
            problems.append(f"the waiting job was granted {reopens - job:.1f} s before the pause of one lease ended")
    elif name == "api_killed":
        exited = d.get("api_exited_after_s")
        if not (_number(exited) and 0 <= exited <= 10):
            problems.append("the API container (and its child) was not shown gone after the kill")
        if not _ordered(d.get("granted"), d.get("api_killed")):
            problems.append("the training was not holding its slot when the API was killed")
        # The dead holder's lease as Redis held it once nothing could renew it: its expiry is the
        # earliest moment another holder may be granted the slot.
        job, killed, holders = d.get("job_granted"), d.get("api_killed"), d.get("lease_holders_after_kill")
        if not (d.get("lease_state_read") is True and isinstance(holders, list) and len(holders) == 1
                and _number(holders[0]) and _number(killed) and killed < holders[0] <= killed + lease + 1):  # fmt: skip
            problems.append(f"the dead holder's lease was not recorded after the kill (holders: {holders})")
        elif not _number(job):
            problems.append("the waiting job's grant was not recorded")
        elif job < holders[0] - CLOCK_TOLERANCE_SECONDS:
            problems.append(f"the waiting job was granted {holders[0] - job:.1f} s before the dead holder's lease ran out")
        elif job > holders[0] + REPLACEMENT_WITHIN_SECONDS:
            problems.append(f"the waiting job was granted {job - holders[0]:.1f} s after the lease ran out "
                            f"(at most {REPLACEMENT_WITHIN_SECONDS} s)")  # fmt: skip
        if d.get("api_healthy_again") is not True:
            problems.append("the API did not come back healthy")
        if d.get("job_status") != "succeeded":
            problems.append(f"the waiting job ended {d.get('job_status')}")
    elif name == "backup_off_server":
        if not (_count(d.get("exit")) and d["exit"] == 0):
            problems.append("ada-backup.sh failed")
    elif name == "restore_on_server":
        if d.get("restored") is not True:
            problems.append("restore.sh did not restore")
    else:
        problems.append(f"unknown drill {name}")
    return problems


def evaluate(report: Any, hosts: Any, run: Any, browser: Any, drill: Any, manual: Any, files: Any = None,
             sample_problems: list[str] | None = None) -> dict[str, Any]:  # fmt: skip
    """A0-A9 from the run's files. Missing, malformed or unbound evidence fails its criterion; every
    value is checked for its type (a finite number, a count, the exact schema) before it is used."""
    report = report if isinstance(report, dict) else {}
    run = run if isinstance(run, dict) else {}
    browser = browser if isinstance(browser, dict) else None
    drill = drill if isinstance(drill, dict) else None
    manual = manual if isinstance(manual, dict) else {}
    files = files if isinstance(files, dict) else {}
    why: dict[str, list[str]] = {}

    def need(criterion: str, condition: bool, reason: str) -> None:
        if not condition:
            why.setdefault(criterion, []).append(reason)

    # Binding: one run, one release, every part of its identity, the files it measured.
    run_id, release = run.get("run_id"), run.get("release")
    for problem in _release_problems(release):
        need("A0", False, f"release identity: {problem}")
    need("A0", isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id) is not None, "no valid run id")
    need("A0", isinstance(release, dict) and run.get("release_at_end") == release,
         "the release at the end of the run is not the one at its start (or not recorded)")
    recorded_files = run.get("files") if isinstance(run.get("files"), dict) else {}
    for name in ("report.json", "samples.jsonl"):
        recorded = recorded_files.get(name)
        need("A0", isinstance(recorded, str) and recorded == files.get(name),
             f"{name} is not the file measured (its checksum differs or was not recorded)")
    tag = release.get("tag") if isinstance(release, dict) else None

    def same_run(evidence: dict[str, Any] | None) -> bool:
        """The same run id and the whole same release identity (tag, digests, running images)."""
        return (isinstance(evidence, dict) and isinstance(run_id, str) and evidence.get("run_id") == run_id
                and isinstance(release, dict) and evidence.get("release") == release)  # fmt: skip

    # The capacity the release runs with: its settings file and the running api and worker, the
    # same at both ends of the run. The combined maximum and the drills are judged against it.
    configuration = run.get("configuration")
    capacity, configuration_problems = _configuration_problems(configuration, release)
    for problem in configuration_problems:
        need("A0", False, f"runtime configuration: {problem}")
    need("A0", isinstance(configuration, dict) and run.get("configuration_at_end") == configuration,
         "the runtime configuration at the end of the run is not the one at its start (or not recorded)")

    # A1's workload manifest first: the measured run is its span, from the first workload's start
    # to the last one's end.
    since, until = run.get("since"), run.get("until")
    timed = _number(since) and _number(until) and until > since
    need("A0", timed, "the run's start and end were not recorded")
    by_name, manifest_problems = _manifest(report.get("phases"), since, until)
    for problem in manifest_problems:
        need("A1", False, problem)
    first, last = REQUIRED_PHASES[0][0], REQUIRED_PHASES[-1][0]
    measured = (by_name[first]["start"], by_name[last]["end"]) if not manifest_problems else None

    # A0: one ordered series of complete host samples covering the measured run, a swap-in rate
    # measured from real pairs of samples, the benchmark's own telemetry, the kernel log, the logs.
    series, series_problems = _host_series(hosts, since, until)
    for problem in [*(sample_problems or []), *series_problems]:
        need("A0", False, problem)
    times = [h["t"] for h in series]
    uncovered = _coverage(times, *measured, MIN_SAMPLES_PER_SECOND) if measured else "its boundaries are unknown"
    need("A0", uncovered is None, f"host samples do not cover the measured run: {uncovered}")
    swap_in = _swap_in_rate(series)
    need("A0", swap_in is not None, f"no swap-in rate could be measured (no two valid samples "
                                    f"{A4_WINDOW_SECONDS // 2} to {A4_WINDOW_SECONDS} s apart)")  # fmt: skip
    complete = not sample_problems and not series_problems and uncovered is None and swap_in is not None
    telemetry = report.get("telemetry") if isinstance(report.get("telemetry"), dict) else {}
    need("A0", telemetry.get("complete") is True and telemetry.get("problems") == [],
         "the benchmark's telemetry is incomplete")
    need("A0", run.get("kernel_readable") is True, "the kernel log was not read")
    logs = run.get("logs") if isinstance(run.get("logs"), dict) else {}
    logs_ok = (logs.get("ok") is True and _count(logs.get("malformed")) and logs["malformed"] == 0
               and _count(logs.get("records")) and logs["records"] > 0)  # fmt: skip
    need("A0", logs_ok, "the API and worker logs were not read completely (or held malformed records)")

    # A1: the combined maximum achieved against the capacity the release runs with (every slot,
    # and as many model loads at once as it allows: never fewer), measured while host telemetry
    # covered it; the browser smoke; 5xx only if provoked.
    combined = by_name.get("heavy: combined maximum") or {}
    overlap = combined.get("overlap") if isinstance(combined.get("overlap"), dict) else {}
    slots = {kind: capacity[name] for kind, name in SLOT_SETTINGS.items()} if capacity else None
    loads = capacity["ML_MAX_MODEL_LOADS"] if capacity else None
    need("A1", capacity is not None, "the capacity the release runs with is unknown (the runtime configuration "
                                     "was not bound): the combined maximum cannot be judged")  # fmt: skip
    wanted, peak = overlap.get("model_loads_wanted"), overlap.get("model_loads_peak_in_window")
    if loads is not None:
        need("A1", wanted == loads, f"the combined maximum asked for {_shown(wanted)} model loads at once; "
                                    f"the release allows {loads}")  # fmt: skip
        need("A1", not (_count(peak) and peak > loads), f"{peak} model loads at once: more than the release's {loads}")
    window = overlap.get("window")
    window_ok = (isinstance(window, list) and len(window) == 2 and all(_number(t) for t in window)
                 and window[0] < window[1] and _number(combined.get("start")) and _number(combined.get("end"))
                 and combined["start"] <= window[0] and window[1] <= combined["end"])  # fmt: skip
    core, full = overlap.get("core_seconds"), overlap.get("full_seconds")
    consistent = (window_ok and _number(core) and abs(core - (window[1] - window[0])) <= 0.1
                  and _number(full) and 0 <= full <= core + 0.1)  # fmt: skip
    need("A1", consistent, "the combined maximum's every-slot window is not an interval within its phase "
                           "(or its seconds do not match it)")  # fmt: skip
    achieved = (combined.get("ok") is True and consistent and full >= mb.MIN_FULL_OVERLAP_SECONDS
                and core >= mb.MIN_FULL_OVERLAP_SECONDS and slots is not None and overlap.get("expected") == slots
                and overlap.get("peaks") == slots and wanted == loads and _count(peak) and peak == loads)  # fmt: skip
    need("A1", achieved, "the combined maximum did not hold every slot of the release at once with overlapping model loads")
    held = (_coverage(times, window[0], window[1], MIN_WINDOW_SAMPLES_PER_SECOND, minimum=3)
            if window_ok else "no valid window")  # fmt: skip
    need("A1", held is None and complete, f"no host telemetry while every slot was held (the overlap's memory was "
                                          f"not measured): {held or 'the host telemetry is not valid evidence'}")  # fmt: skip
    need("A1", same_run(browser) and _count((browser or {}).get("exit")) and browser["exit"] == 0
         and "ALL CHECKS PASSED" in str(browser.get("result_line")),
         "no passing browser smoke of this run and release")  # fmt: skip
    answers, provoked = run.get("http_5xx"), run.get("provoked_busy")
    need("A1", isinstance(provoked, dict) and isinstance(answers, list), "the 5xx answers were not recorded")
    for answer in answers if isinstance(answers, list) else []:
        if not isinstance(answer, dict):
            need("A1", False, f"a 5xx record that is not one: {_shown(answer)}")
            continue
        rid = answer.get("request_id")
        verified = (answer.get("status") == 503 and isinstance(rid, str) and bool(rid)
                    and isinstance(provoked, dict) and provoked.get(rid) == "SERVER_BUSY")  # fmt: skip
        need("A1", verified, f"a {answer.get('status')} on {answer.get('path')} that the test did not provoke")

    # A2: no out-of-memory kill, no restart: every counter read, for every service, and every source.
    counter_problems = _counter_problems(report)
    for problem in counter_problems:
        need("A2", False, problem)
    kernel, docker_events = run.get("kernel_oom"), run.get("docker_events")
    sources = (isinstance(kernel, list) and isinstance(docker_events, list)
               and all(isinstance(e, str) for e in docker_events) and run.get("host_events_readable") is True)  # fmt: skip
    need("A2", sources, "the kernel's or Docker's events were not recorded")
    if not counter_problems:
        killed = {s: v for s, v in report["oom_killed"].items() if v}
        counted = {k: {s: v for s, v in report[k].items() if v} for k in ("oom_events", "restarts")}
        need("A2", not killed and not any(counted.values()),
             f"an out-of-memory kill or a container restart: {counted}, OOMKilled {sorted(killed)}")
    need("A2", sources and not kernel and not any(" docker_oom " in e for e in docker_events),
         "an out-of-memory kill or a container restart (the kernel's or Docker's events)")

    # A3, A4: the host's memory and swap, only from a valid, covering series.
    min_available = min(h["available"] for h in series) / MIB if complete else None
    max_swap = max(h["swap_total"] - h["swap_free"] for h in series) / MIB if complete else None
    unmeasured = "not measured (the host telemetry is not valid evidence)"
    need("A3", min_available is not None and min_available >= A3_MIN_AVAILABLE_MIB,
         f"available memory {f'{min_available:.0f} MiB' if min_available is not None else unmeasured}")
    need("A4", max_swap is not None and max_swap <= A4_MAX_SWAP_MIB,
         f"swap in use {f'{max_swap:.0f} MiB' if max_swap is not None else unmeasured}")
    need("A4", complete and swap_in is not None and swap_in <= A4_MAX_SWAP_IN_MIB_PER_SECOND,
         f"swap-in {f'{swap_in} MiB/s' if complete and swap_in is not None else unmeasured}")

    # A5: /health, and every operation's active-time ratio present and within bounds.
    health = report.get("health") if isinstance(report.get("health"), dict) else {}
    need("A5", _number(health.get("p95_ms")) and health["p95_ms"] < A5_HEALTH_P95_MS
         and _count(health.get("failed")) and health["failed"] == 0,
         f"/health p95 {health.get('p95_ms')} ms, {health.get('failed')} failed")  # fmt: skip
    need("A5", timed and _count(health.get("probes")) and health["probes"] >= 0.5 * (until - since),
         f"/health was probed {health.get('probes')} times: too few for the run")
    concurrency = by_name.get("heavy: concurrency") or {}
    ratios = concurrency.get("active_ratios") if isinstance(concurrency.get("active_ratios"), dict) else {}
    for operation in REQUIRED_RATIOS:
        value = ratios.get(operation)
        need("A5", _number(value) and value <= A5_MAX_ACTIVE_RATIO, f"{operation}: active ratio {value}")

    # A6: connections (the probe must have answered).
    connections = report.get("postgres_connections") if isinstance(report.get("postgres_connections"), dict) else {}
    peak_total, polls, answered = connections.get("peak_total"), connections.get("polls"), connections.get("answered")
    need("A6", _count(peak_total) and 0 < peak_total <= A6_MAX_CONNECTIONS, f"connections peak {peak_total}")
    need("A6", _count(polls) and polls > 0 and _count(answered) and 0.5 * polls <= answered <= polls,
         f"the connection probe answered {answered} of {polls} polls")

    # A7: MLflow.
    criteria = report.get("criteria") if isinstance(report.get("criteria"), dict) else {}
    need("A7", criteria.get("P7 MLflow keeps this run's tracking") is True, "MLflow lost a run")

    # A8: the forbidden events, counted in logs that were read and that saw the run.
    events = run.get("admission_events")
    counted_events = isinstance(events, dict) and set(events) == set(A8_FORBIDDEN) and all(map(_count, events.values()))
    need("A8", counted_events, "the admission events were not counted")
    need("A8", counted_events and all(events[n] == 0 for n in A8_FORBIDDEN), f"admission events: {events}")
    granted = run.get("admissions_granted")
    need("A8", logs_ok and _count(granted) and granted >= MIN_HEAVY_ADMISSIONS,
         "the logs did not show the run's admissions: a count of 0 proves nothing")

    # A9: every drill, from its own times, against the lease the release runs with; the operator's
    # steps; all of this run, release and runtime configuration.
    lease = (drill or {}).get("lease_seconds")
    need("A9", same_run(drill), "no drills of this run and release")
    need("A9", _number(lease) and capacity is not None and lease == capacity["ADMISSION_LEASE_SECONDS"],
         f"the drills were timed against a lease of {_shown(lease)} s, not the "
         f"{capacity['ADMISSION_LEASE_SECONDS'] if capacity else 'unknown'} s the release runs with")  # fmt: skip
    identity = _runtime_identity(configuration)
    need("A9", identity is not None and _runtime_identity((drill or {}).get("configuration")) == identity,
         "the drills ran with another runtime configuration than the measured run (or it was not recorded)")
    for name in REQUIRED_DRILLS:
        entry = (drill or {}).get(name)
        if not isinstance(entry, dict):
            need("A9", False, f"drill {name} missing")
            continue
        for problem in _drill_problems(name, entry, float(lease) if _number(lease) else 30.0):
            need("A9", False, f"{name}: {problem}")
    for item in MANUAL_ITEMS:
        entry = manual.get(item)
        need("A9", isinstance(entry, dict) and entry.get("passed") is True and same_run(entry)
             and isinstance(entry.get("detail"), str) and bool(entry["detail"].strip()),
             f"operator step {item} missing, failed, without what was observed, or of another run or release")  # fmt: skip

    names = {
        "A0": "A0 telemetry, host counters, kernel log, complete logs, bound to the release and its configuration",
        "A1": "A1 every workload, the combined maximum achieved, the browser smoke; no 5xx but a provoked busy",
        "A2": "A2 no out-of-memory kill, no container restart",
        "A3": f"A3 host available memory >= {A3_MIN_AVAILABLE_MIB} MiB",
        "A4": f"A4 swap <= {A4_MAX_SWAP_MIB} MiB, swap-in <= {A4_MAX_SWAP_IN_MIB_PER_SECOND} MiB/s over {A4_WINDOW_SECONDS} s",
        "A5": f"A5 /health p95 < {A5_HEALTH_P95_MS} ms; every active time <= {A5_MAX_ACTIVE_RATIO}x alone",
        "A6": f"A6 <= {A6_MAX_CONNECTIONS} PostgreSQL connections (with the probe)",
        "A7": "A7 MLflow keeps every run of this run",
        "A8": "A8 no revocation, overdue stop or unkillable step, in logs that saw the run",
        "A9": "A9 the drills (from their own times), a reboot, a rollback and a restore from S3",
    }  # fmt: skip
    verdicts = {label: key not in why for key, label in names.items()}
    answer_bytes = run.get("answer_bytes") if isinstance(run.get("answer_bytes"), list) else []
    return {
        "criteria": verdicts, "passed": all(verdicts.values()), "why": why,
        "measured": {"run_id": run_id, "release": tag, "capacity": capacity,
                     "min_available_mib": round(min_available) if min_available is not None else None,
                     "max_swap_mib": round(max_swap, 1) if max_swap is not None else None,
                     "max_swap_in_mib_per_second": swap_in if complete else None,
                     "health": health, "active_ratios": ratios, "postgres_connections": connections,
                     "combined_overlap": {k: overlap.get(k) for k in ("core_seconds", "full_seconds", "peaks",
                                                                      "expected", "model_loads_peak_in_window")},
                     "max_answer_bytes": max((b for b in answer_bytes if _count(b)), default=None)},
    }  # fmt: skip


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def strict_json(text: str) -> Any:
    """JSON as the standard defines it: Python's NaN, Infinity and -Infinity are refused."""
    return json.loads(text, parse_constant=_reject_constant)


def read_samples(path: Path) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """The host samples of samples.jsonl in the file's order, and what is wrong with the file:
    every line must be a strict JSON object."""
    if not path.exists():
        return None, ["samples.jsonl is missing"]
    hosts: list[dict[str, Any]] = []
    malformed = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = strict_json(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(record, dict):
            malformed += 1
        elif record.get("kind") == "host":
            hosts.append(record)
    return hosts, [f"samples.jsonl has {malformed} malformed lines"] if malformed else []


def cmd_evaluate(args: argparse.Namespace) -> int:
    out = Path(args.out)

    def load(name: str) -> Any:
        path = out / name
        if not path.exists():
            return None
        try:
            return strict_json(path.read_text(encoding="utf-8"))
        except ValueError:
            return None  # a broken file is missing evidence

    hosts, sample_problems = read_samples(out / "samples.jsonl")
    files = {name: _sha256(out / name) for name in ("report.json", "samples.jsonl") if (out / name).exists()}
    result = evaluate(load("report.json"), hosts, load("acceptance-run.json"), load("acceptance-browser.json"),
                      load("acceptance-drills.json"), load("acceptance-manual.json"), files, sample_problems)  # fmt: skip
    (out / "acceptance.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    lines = ["# 4 GiB production acceptance", "",
             f"Run {result['measured']['run_id']}, release {result['measured']['release']}", "",
             "| Criterion | Result |", "|---|---|"]  # fmt: skip
    lines += [f"| {name} | {'PASS' if ok else 'FAIL'} |" for name, ok in result["criteria"].items()]
    for key, reasons in sorted(result["why"].items()):
        lines += ["", f"{key} failed: " + "; ".join(reasons)]
    lines += ["", f"Measured: {json.dumps(result['measured'])}"]
    (out / "acceptance.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0 if result["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="the measured run, on the instance")
    run.add_argument("--release", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--label", default="")
    run.add_argument("--idle-seconds", type=int, default=300)
    run.set_defaults(func=cmd_run)
    drill = sub.add_parser("drills", help="the A9 drills, on the instance, after the measured run")
    drill.add_argument("--release", required=True)
    drill.add_argument("--out", required=True)
    drill.set_defaults(func=cmd_drills)
    browser = sub.add_parser("browser", help="the browser smoke, on the instance after the measured run")
    browser.add_argument("--release", required=True)
    browser.add_argument("--out", required=True)
    browser.add_argument("--network", default="ada_edge")
    browser.add_argument("--base-url", default="http://frontend:8080")
    browser.set_defaults(func=cmd_browser)
    record = sub.add_parser("record", help="an operator's drill: reboot, rollback, s3_restore")
    record.add_argument("--release", required=True)
    record.add_argument("--out", required=True)
    record.add_argument("--item", required=True, choices=MANUAL_ITEMS)
    record.add_argument("--passed", required=True, choices=("yes", "no"))
    record.add_argument("--detail", default="")
    record.set_defaults(func=cmd_record)
    evaluation = sub.add_parser("evaluate", help="A0-A9 from the folder's files")
    evaluation.add_argument("--out", required=True)
    evaluation.set_defaults(func=cmd_evaluate)
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
