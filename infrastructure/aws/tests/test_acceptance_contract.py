"""The acceptance collector and evaluator together (scripts/acceptance.py): the real `run`,
`drills`, `browser`, `record` and `evaluate`, end to end, against a stand-in production stack.
Its boundaries are faked, nothing else:

- `docker` is a small client of FakeStack (below): compose's ps, logs, exec, stop, start,
  restart and kill; inspect, info, image inspect, exec, run and stop;
- the stack: an admission store in a fake Redis (the hash, its leases and pause, its run id,
  restarts, lost state), the API and worker holding, renewing and losing slots in real time,
  the API killed, JSON logs as the services write them, model loads within the limit;
- the host: the benchmark's own sampler (its code, unchanged) on a fake /proc and cgroup tree;
  each container's settings read by the real get_settings() on that container's environment.

Workloads that only make load (the smokes, the alone and concurrency phases) answer at once;
the combined maximum's own measurement, every drill, the sampler, the probes and both files'
assembly run as on the instance. What the evaluator receives is what the collector wrote: the
17-phase manifest, the runtime settings and release identity, ordered telemetry covering the
intervals, A0-A9's exact schema, every drill and operator step; and an incomplete collection
fails."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import REPO

sys.path.insert(0, str(REPO / "scripts"))
import acceptance  # noqa: E402
import memory_benchmark as mb  # noqa: E402

TAG = "sha-" + "4" * 40
REGISTRY = "123456789012.dkr.ecr.eu-central-1.amazonaws.com"
DIGESTS = {kind: "sha256:" + hashlib.sha256(kind.encode()).hexdigest() for kind in ("host", "backend", "frontend", "mlflow")}
IMAGES = {f"ADA_{kind.upper()}_IMAGE": f"{REGISTRY}/ai-data-analyst-{kind}:{TAG}@{DIGESTS[kind]}"
          for kind in ("backend", "frontend", "mlflow")}  # fmt: skip
CAPACITY = {"ADMISSION_UPLOAD_SLOTS": "1", "ADMISSION_QUERY_SLOTS": "2", "ADMISSION_TRAINING_SLOTS": "1",
            "ML_MAX_MODEL_LOADS": "2", "ADMISSION_LEASE_SECONDS": "5"}  # fmt: skip  # the shortest lease the app allows
SERVICES = tuple(mb.APP_SERVICES)
TRAINING_SECONDS = {"a9-cutoff": 60.0, "a9-restart": 8.0, "a9-lost": 60.0, "a9-crash": 60.0}

DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, urllib.request
request = urllib.request.Request(os.environ["FAKE_DOCKER_URL"], method="POST",
                                 data=json.dumps({"argv": sys.argv[1:]}).encode())
with urllib.request.urlopen(request, timeout=900) as response:
    answer = json.loads(response.read())
sys.stdout.write(answer["stdout"])
sys.stderr.write(answer["stderr"])
sys.exit(answer["code"])
'''


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


class FakeStack:
    """The production stack as the collector meets it: containers, Redis, the API, the worker."""

    def __init__(self, root: Path, worker_settings: dict[str, str] | None = None,
                 everywhere: dict[str, str] | None = None) -> None:  # fmt: skip
        self.root = root
        self.lock = threading.RLock()
        self.capacity = {**CAPACITY, **(everywhere or {})}
        self.ids = {s: hashlib.sha256(f"container-{s}".encode()).hexdigest() for s in SERVICES}
        self.image_ids = {s: "sha256:" + hashlib.sha256(f"image-{s}".encode()).hexdigest() for s in SERVICES}
        self.image_ids["worker"] = self.image_ids["api"]  # one backend image
        self.refs = {"api": IMAGES["ADA_BACKEND_IMAGE"], "worker": IMAGES["ADA_BACKEND_IMAGE"],
                     "frontend": IMAGES["ADA_FRONTEND_IMAGE"], "mlflow": IMAGES["ADA_MLFLOW_IMAGE"],
                     "postgres": "postgres:17-alpine@sha256:" + "0" * 64, "redis": "redis:7-alpine@sha256:" + "1" * 64}
        backend = {**self.capacity, "QUERY_MAX_PER_USER_PER_MINUTE": "600", "ADMISSION_STORE": "redis",
                   "CELERY_BROKER_URL": "redis://:placeholder@redis:6379/0", "AWS_S3_BUCKET": "placeholder",
                   "DATABASE_URL": "postgresql+psycopg://ada_app:placeholder@postgres:5432/ada", "JWT_SECRET": "p" * 64}
        self.env = {s: dict(backend) if s in ("api", "worker") else {} for s in SERVICES}
        self.env["worker"].update(worker_settings or {})
        self.running = dict.fromkeys(SERVICES, True)
        self.redis: dict[str, Any] = {"run_id": uuid.uuid4().hex, "data": {}}
        self.logs: list[tuple[str, dict[str, Any]]] = []
        self.jobs: dict[str, str] = {}
        self.loads = threading.BoundedSemaphore(int(self.capacity["ML_MAX_MODEL_LOADS"]))
        self.sampler: subprocess.Popen[bytes] | None = None
        self.sampler_lifetime: float | None = None  # the sampler dies after this many seconds
        self.lease_unreadable_after_kill = False
        self.killed_at: float | None = None
        self.settings_cache: dict[str, str] = {}
        self.lease = float(self.capacity["ADMISSION_LEASE_SECONDS"])
        self._host_files()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.varying = True
        threading.Thread(target=self._vary, daemon=True).start()

    # --- the host: /proc and the cgroups the sampler reads ------------------------------------

    def _host_files(self) -> None:
        self.proc, self.cgroups = self.root / "proc", self.root / "cgroup"
        (self.proc / "1").mkdir(parents=True)
        (self.proc / "1" / "comm").write_text("systemd\n")
        for pid, service in enumerate(("api", "worker", "mlflow"), start=101):
            (self.proc / str(pid)).mkdir()
            (self.proc / str(pid) / "cgroup").write_text(f"0::/system.slice/docker-{self.ids[service]}.scope\n")
            (self.proc / str(pid) / "status").write_text(f"Name:\t{service}\nRssAnon:\t{40000 + pid} kB\n"
                                                         "RssFile:\t1000 kB\nVmSwap:\t0 kB\n")  # fmt: skip
        for service in SERVICES:
            (self.cgroups / "system.slice" / f"docker-{self.ids[service]}.scope").mkdir(parents=True)
        self.tick = 0
        self._write_host()

    def _write_host(self) -> None:
        self.tick += 1
        _atomic(self.proc / "meminfo", f"MemTotal:        4026532 kB\nMemAvailable:    {2048000 + self.tick % 7 * 1000} kB\n"
                                       "SwapTotal:       1048572 kB\nSwapFree:        1000000 kB\n")
        _atomic(self.proc / "vmstat", f"pgpgin 1\npswpin {100 + self.tick // 10}\npswpout {200 + self.tick // 20}\n")
        for i, service in enumerate(SERVICES):
            folder = self.cgroups / "system.slice" / f"docker-{self.ids[service]}.scope"
            anon = (50 + i * 10) * 1024 * 1024 + (self.tick * 4096 * (i + 1)) % (8 * 1024 * 1024)
            _atomic(folder / "memory.stat", f"anon {anon}\nshmem 0\nfile 1048576\nfile_mapped 0\ninactive_file 0\n")
            _atomic(folder / "memory.current", f"{anon + 1048576}\n")
            _atomic(folder / "memory.swap.current", "0\n")
            _atomic(folder / "memory.events", "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n")

    def _vary(self) -> None:
        while self.varying:
            with self.lock:
                self._write_host()
            time.sleep(0.5)

    def close(self) -> None:
        self.varying = False
        if self.sampler and self.sampler.poll() is None:
            self.sampler.kill()
        self.server.shutdown()

    # --- the services' logs ---------------------------------------------------------------------

    def log(self, service: str, message: str, key: str, **fields: Any) -> None:
        record = {"timestamp": _stamp(time.time()), "level": "INFO", "message": message,
                  ("job_id" if service == "worker" else "request_id"): key, **fields}  # fmt: skip
        with self.lock:
            self.logs.append((service, record))

    # --- admission, as app/core/admission.py does it in Redis -------------------------------------

    def _hash(self, kind: str) -> dict[str, str]:
        return self.redis["data"].setdefault(f"ada:admission:v2:{kind}", {})

    def _open(self, kind: str, now: float) -> bool:
        """A kind whose state is missing or of another Redis server starts the pause of one lease."""
        h = self._hash(kind)
        if h.get("server") != self.redis["run_id"] or "opens" not in h:
            h["server"], h["opens"] = self.redis["run_id"], f"{now + self.lease:.6f}"
        return float(h["opens"]) <= now

    def acquire(self, kind: str, key: str, service: str) -> str | None:
        started = time.time()
        while self.running[service]:
            with self.lock:
                now = time.time()
                if self.running["redis"] and self._open(kind, now):
                    h = self._hash(kind)
                    for field in [f for f, v in h.items() if f.startswith("t:") and float(v) <= now]:
                        del h[field]  # a lease that ran out
                    slots = int(self.capacity[{"upload": "ADMISSION_UPLOAD_SLOTS", "query": "ADMISSION_QUERY_SLOTS",
                                               "training": "ADMISSION_TRAINING_SLOTS"}[kind]])
                    if sum(1 for f in h if f.startswith("t:")) < slots:
                        token = uuid.uuid4().hex
                        h["t:" + token] = f"{now + self.lease:.6f}"
                        self.log(service, "admission_granted", key, kind=kind, waited_seconds=round(now - started, 3))
                        return token
            time.sleep(0.05)
        return None

    def hold(self, kind: str, key: str, service: str, seconds: float) -> str:
        """A heavy step holding its slot: renewed every second; revoked as unconfirmed 2 s after its
        last confirmed renewal (Redis unreachable), as lost when its lease is gone; nothing renews it
        once its process is dead. "done", "revoked" or "dead"."""
        token = self.acquire(kind, key, service)
        if token is None:
            return "dead"
        confirmed = time.time()
        end = confirmed + seconds
        while time.time() < end:
            time.sleep(0.1)
            if not self.running[service]:
                return "dead"
            with self.lock:
                now = time.time()
                if self.running["redis"]:
                    h = self._hash(kind)
                    if "t:" + token not in h:
                        return self._revoke(service, key, "lost", self.lease - (now - confirmed))
                    if h.get("server") != self.redis["run_id"]:  # a restarted Redis: its pause starts now
                        h["server"], h["opens"] = self.redis["run_id"], f"{now + self.lease:.6f}"
                    if now - confirmed >= 1.0:
                        h["t:" + token], confirmed = f"{now + self.lease:.6f}", now
                elif now - confirmed >= 2.0:
                    return self._revoke(service, key, "unconfirmed", self.lease - (now - confirmed))
        with self.lock:
            self._hash(kind).pop("t:" + token, None)
            self.log(service, "admission_released", key, kind=kind, held_seconds=round(seconds, 3))
        return "done"

    def _revoke(self, service: str, key: str, reason: str, spare: float) -> str:
        self.log(service, "admission_revoked", key, reason=reason)
        time.sleep(0.02)
        self.log(service, "admission_step_stopped", key, seconds_to_spare=round(spare, 2))
        return "revoked"

    def job(self, job_id: str) -> str:
        self.jobs[job_id] = "running"
        outcome = self.hold("training", job_id, "worker", 1.0)
        self.jobs[job_id] = "succeeded" if outcome == "done" else "failed"
        return self.jobs[job_id]

    # --- the API, for mb.request, mb.upload and mb.account ------------------------------------------

    def request(self, method: str, path: str, token: str | None = None, body: Any = None, raw: bytes | None = None,
                content_type: str = "application/json", timeout: float = 60, base: str | None = None,
                request_id: str | None = None) -> tuple[int, Any]:  # fmt: skip
        if not self.running["api"]:
            raise urllib.error.URLError("connection refused")
        if path == "/health":
            return 200, {"status": "ok"}
        key = request_id or uuid.uuid4().hex
        parts = path.strip("/").split("/")
        if method == "POST" and parts[-1] == "models":
            seconds = TRAINING_SECONDS.get(key, 11.0 if key.startswith("comb-") else 0.2)
            outcome = self.hold("training", key, "api", seconds)
            if outcome == "dead":
                raise ConnectionResetError("the API died during the request")
            if outcome == "revoked":
                return 503, {"error": {"code": "SERVER_BUSY"}}
            return 201, {"model_id": uuid.uuid4().hex, "tracking": {"run_id": None}}
        if method == "POST" and parts[-1] == "jobs":
            job_id = str(uuid.uuid4())
            self.jobs[job_id] = "queued"
            threading.Thread(target=self.job, args=(job_id,), daemon=True).start()
            return 202, {"id": job_id, "status": "queued"}
        if method == "GET" and parts[-2] == "jobs":
            return 200, {"id": parts[-1], "status": self.jobs.get(parts[-1], "failed")}
        if method == "POST" and parts[-1] == "predictions":
            with self.loads:  # ML_MAX_MODEL_LOADS loads at once in the process
                started = time.time()
                time.sleep(1.5)
                self.log("api", "ml_model_loaded", key, model_id=parts[-2], load_seconds=round(time.time() - started, 3))
            return 200, {"predictions": [{"label": "no"}]}
        return 404, {"error": {"code": "NOT_FOUND"}}

    def upload(self, token: str, path: Path, timeout: float = 600, request_id: str | None = None) -> tuple[int, Any]:
        if not self.running["api"]:
            raise urllib.error.URLError("connection refused")
        if request_id:  # the combined maximum's upload: it holds its slot while the rest runs
            if self.hold("upload", request_id, "api", 14.0) != "done":
                return 503, {"error": {"code": "SERVER_BUSY"}}
        return 201, {"dataset": {"id": uuid.uuid4().hex}}

    # --- docker, as the fake CLI asks --------------------------------------------------------------

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        stack = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's name
                argv = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["argv"]
                try:
                    out, err, code = stack.docker(argv)
                except Exception as exc:  # noqa: BLE001 - the CLI reports it, the test sees it
                    out, err, code = "", f"fake docker: {type(exc).__name__}: {exc}\n", 125
                payload = json.dumps({"stdout": out, "stderr": err, "code": code}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_: Any) -> None:
                pass

        return Handler

    def _service_of(self, cid: str) -> str | None:
        return next((s for s, full in self.ids.items() if full.startswith(cid) and len(cid) >= 12), None)

    def _settings(self, service: str) -> str:
        """The container's effective settings: the release's own get_settings() on its environment."""
        cached = json.dumps(self.env[service], sort_keys=True)
        if cached not in self.settings_cache:
            result = subprocess.run([sys.executable, "-c", acceptance.SETTINGS_SCRIPT], capture_output=True, text=True,
                                    cwd=REPO / "backend", env={"PATH": os.environ["PATH"], **self.env[service]})  # fmt: skip
            self.settings_cache[cached] = result.stdout if result.returncode == 0 else ""
        return self.settings_cache[cached]

    def docker(self, argv: list[str]) -> tuple[str, str, int]:
        if argv[:1] == ["compose"]:
            i = 1
            while i < len(argv) and argv[i] in ("-p", "-f", "--env-file", "--profile"):
                i += 2
            return self.compose(argv[i:])
        command = argv[0]
        if command == "info":
            return json.dumps({"ServerVersion": "fake", "OperatingSystem": "fake", "KernelVersion": "6.1", "NCPU": 2,
                               "Architecture": "x86_64", "MemTotal": 4 << 30, "CgroupVersion": "2"}), "", 0
        if command == "inspect":
            fmt = argv[argv.index("--format") + 1] if "--format" in argv else None
            service = self._service_of(argv[-1])
            if service is None:
                return "", f"Error: No such object: {argv[-1]}\n", 1
            cid = self.ids[service]
            if fmt == "{{.Id}}":
                return cid + "\n", "", 0
            if fmt == "{{.Config.Image}}":
                return self.refs[service] + "\n", "", 0
            if fmt and fmt.startswith("{{json .State}}"):
                state = {"OOMKilled": False, "Status": "running" if self.running[service] else "exited"}
                return f"{json.dumps(state)}|0\n", "", 0
            return json.dumps([{"Id": cid, "Image": self.image_ids[service],
                                "Config": {"Image": self.refs[service], "Env": [f"{k}={v}" for k, v in self.env[service].items()]},
                                "HostConfig": {"CpusetCpus": "", "Memory": 0, "MemorySwap": 0}}]), "", 0  # fmt: skip
        if argv[:2] == ["image", "inspect"]:
            digests = [f"{REGISTRY}/ai-data-analyst-backend@{DIGESTS['backend']}"] if argv[-1] == self.image_ids["api"] else []
            return json.dumps(digests) + "\n", "", 0
        if command == "exec":  # docker exec <container> python -c <the settings script>
            service = self._service_of(argv[1])
            if service in ("api", "worker") and argv[2:4] == ["python", "-c"] and self.running[service]:
                return self._settings(service), "", 0
            return "", "Error: container is not running\n", 1
        if command == "run" and "ada-memory-sampler" in argv:
            return self._start_sampler(argv)
        if command == "run" and any("playwright" in a for a in argv):  # the browser smoke
            return "  [PASS] login\nRESULT: ALL CHECKS PASSED (14/14)\n", "", 0
        if command in ("stop", "rm") and argv[-1] == "ada-memory-sampler":
            if self.sampler and self.sampler.poll() is None:
                self.sampler.terminate()
                self.sampler.wait(10)
            return "", "", 0
        return "", f"fake docker: {' '.join(argv)[:80]} is not part of the stand-in\n", 125

    def _start_sampler(self, argv: list[str]) -> tuple[str, str, int]:
        volumes = dict(reversed(argv[i + 1].rsplit(":", 1)) for i, a in enumerate(argv) if a == "-v")
        out = Path(volumes["/out"])
        source = (out / "sampler.py").read_text()
        source = source.replace('ROOT = "/host-cgroup"', f'ROOT = "{self.cgroups}"').replace('"/proc', f'"{self.proc}')
        (self.root / "sampler.py").write_text(source)
        targets = argv[argv.index("/out/samples.jsonl") + 1:]
        self.sampler = subprocess.Popen([sys.executable, str(self.root / "sampler.py"), str(out / "samples.jsonl"), *targets])
        if self.sampler_lifetime is not None:
            threading.Timer(self.sampler_lifetime, self.sampler.kill).start()
        return "f" * 64 + "\n", "", 0

    def compose(self, args: list[str]) -> tuple[str, str, int]:
        command = args[0]
        words = [a for a in args[1:] if not a.startswith("-")]
        if command == "ps":
            if "-q" in args:
                service = args[-1]
                return (self.ids[service] + "\n" if self.running.get(service) else ""), "", 0
            if "{{.Service}} {{.ID}}" in args:
                return "".join(f"{s} {self.ids[s][:12]}\n" for s in SERVICES if self.running[s]), "", 0
            if "{{.State}} {{.Health}}" in args:
                return ("running healthy\n" if self.running[args[-1]] else "exited (137) \n"), "", 0
        if command == "logs":
            since = acceptance.mb._epoch(args[args.index("--since") + 1])
            services = [w for w in args[args.index("--since") + 2:] if not w.startswith("-")]
            with self.lock:
                lines = [json.dumps(r) for s, r in self.logs if s in services and mb._epoch(r["timestamp"]) >= since]
            return "".join(line + "\n" for line in lines), "", 0
        if command in ("stop", "start", "restart", "kill"):
            with self.lock:
                for service in words[1:] if command == "kill" else words:
                    if command == "kill" and service == "api":
                        self.killed_at = time.time()
                    self.running[service] = command in ("start", "restart")
                    if service == "redis" and command in ("start", "restart"):
                        self.redis["run_id"] = uuid.uuid4().hex  # a new server, the data kept (AOF)
            return "", "", 0
        if command == "exec":
            i = 1
            while i < len(args) and args[i].startswith("-"):
                i += 2 if args[i] in ("-u", "--user", "-e", "--env", "-w", "--workdir") else 1
            target, rest = args[i], args[i + 1:]
            if not self.running.get(target):
                return "", f'service "{target}" is not running\n', 1
            if target == "redis":  # acceptance.REDIS_CLI: sh -c '... exec redis-cli "$@"' redis-cli <args>
                return self.redis_cli(rest[4:] if rest[:2] == ["sh", "-c"] else rest[1:])
            if target == "postgres" and "pg_stat_activity" in " ".join(rest):
                return "ada=5\nmlflow=3\n", "", 0
            if target == "postgres" and "/scripts/restore.sh" in rest:
                return f"restored {rest[-3]} into {rest[-2]} (6 tables checked against the manifest)\n", "", 0
            if target == "api" and rest[:1] == ["printenv"]:
                value = self.env["api"].get(rest[1])
                return (value + "\n", "", 0) if value is not None else ("", "", 1)
        return "", f"fake compose: {' '.join(args)[:80]} is not part of the stand-in\n", 125

    def redis_cli(self, args: list[str]) -> tuple[str, str, int]:
        with self.lock:
            data, now = self.redis["data"], time.time()
            if args[0] == "HGETALL":
                if self.lease_unreadable_after_kill and self.killed_at is not None:
                    return "", "Error: Server closed the connection\n", 1
                return "".join(f"{k}\n{v}\n" for k, v in data.get(args[1], {}).items()), "", 0
            if args[0] == "TIME":
                return f"{int(now)}\n{int(now % 1 * 1e6)}\n", "", 0
            if args[0] == "INFO":
                return f"# Server\r\nredis_version:7.4.0\r\nrun_id:{self.redis['run_id']}\r\n", "", 0
            if args[0] == "DEL":
                return f"{sum(1 for k in args[1:] if data.pop(k, None) is not None)}\n", "", 0
            if args[0] == "EVAL":  # memory_benchmark.open_admissions: start the pause where it is due
                keys, lease = args[3:3 + int(args[2])], float(args[3 + int(args[2])])
                started = 0
                for key in keys:
                    h = data.setdefault(key, {})
                    if h.get("server") != self.redis["run_id"] or "opens" not in h:
                        h["server"], h["opens"] = self.redis["run_id"], f"{now + lease:.6f}"
                        started += 1
                return f"{started}\n", "", 0
        return "", f"fake redis: {args[:1]} is not part of the stand-in\n", 1


# --- the world around the collector ---------------------------------------------------------------


def _release(root: Path) -> Path:
    release = root / "releases" / TAG
    (release / "env").mkdir(parents=True)
    (release / "bin").mkdir()
    (release / "compose.production.yml").write_text("# the stand-in reads nothing from it\n")
    (release / "env" / "acceptance.env").write_text("".join(f"{k}={v}\n" for k, v in CAPACITY.items()))
    (release / "bin" / "ada-backup.sh").write_text(
        "echo 'backup ada-20261023T030000Z-0a1b2c verified and uploaded' >&2\n")
    (release / "release.env").write_text("".join(f"{k}={v}\n" for k, v in {
        "ADA_IMAGE_TAG": TAG, "ADA_SETTINGS_FILE": release / "env" / "acceptance.env",
        "ADA_HOST_DIGEST": DIGESTS["host"], **IMAGES}.items()))
    return release


def _small(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


def _settings_file(release: Path, **values: str) -> None:
    (release / "env" / "acceptance.env").write_text("".join(f"{k}={v}\n" for k, v in {**CAPACITY, **values}.items()))


class World:
    """FakeStack, the fake CLIs on PATH, and every module setting the collector changes restored."""

    def __init__(self, root: Path, **stack: Any) -> None:
        self.root = root
        self.patch = pytest.MonkeyPatch()
        for name in ("compose", "PROJECT", "COMPOSE_FILE", "ENV_FILE", "BASE", "API_PROBE", "OUTSIDE_BUDGET",
                     "SAMPLER_IMAGE", "SAMPLER_CPUSET", "PG_USER", "REDIS_CLI", "BROWSER_NETWORK", "capacity"):
            self.patch.setattr(mb, name, getattr(mb, name))  # put back at the end
        self.release = _release(root)
        if "everywhere" in stack:
            _settings_file(self.release, **stack["everywhere"])
        self.stack = FakeStack(root / "host", **stack)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER)
        (bin_dir / "journalctl").write_text("#!/bin/sh\nexit 0\n")  # the kernel log: read, and no OOM in it
        for tool in bin_dir.iterdir():
            tool.chmod(0o755)
        run_dir = root / "run"
        run_dir.mkdir()
        (run_dir / "config.env").write_text("ADA_AWS_REGION=eu-central-1\n")
        (root / "host-events.log").write_text("")
        self.patch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        self.patch.setenv("FAKE_DOCKER_URL", f"http://127.0.0.1:{self.stack.server.server_address[1]}/")
        self.patch.setenv("ADA_RUN_DIR", str(run_dir))
        self.patch.setattr(acceptance, "HOST_EVENTS_LOG", root / "host-events.log")
        self.patch.setattr(mb, "request", self.stack.request)
        self.patch.setattr(mb, "upload", self.stack.upload)
        self.patch.setattr(mb, "account", lambda prefix: f"token-{prefix}-{uuid.uuid4().hex[:6]}")
        self.patch.setattr(mb, "make_mixed_xlsx", lambda path, **_: _small(path, b"PK"))  # the upload is the stand-in's
        self.patch.setattr(mb, "make_max_ml_csv", lambda path, **_: _small(path, b"a,b\n1,2\n"))
        self._workloads()

    def _workloads(self) -> None:
        """What only makes load answers at once; what the combined maximum drives holds real slots."""
        stack = self.stack
        latency = {op: {"end_to_end": 2.0, "broker_queue": 0.1, "admission_wait": 0.2, "active": 1.0, "slots": 1,
                        "held": 1.0} for op in mb.Heavy.OPERATIONS}  # fmt: skip
        quick = lambda *_, **__: (True, "RESULT: ALL CHECKS PASSED", {})  # noqa: E731

        def setup(heavy: Any) -> tuple[bool, str, dict[str, Any]]:
            heavy.token, heavy.churn = "token-heavy", "ds-churn"
            heavy.datasets = {"max.csv": "ds-max", "max.xlsx": "ds-xlsx", "max_ml.csv": "ds-ml"}
            return True, "inputs uploaded", {}

        def query_max(heavy: Any, request_id: str | None = None, token: str | None = None,
                      dataset: str | None = None) -> tuple[bool, str, dict[str, Any]]:  # fmt: skip
            outcome = stack.hold("query", request_id or uuid.uuid4().hex, "api", 0.5 if request_id else 0.1)
            return outcome == "done", f"query {outcome}", {}

        def train_max(heavy: Any, request_id: str | None = None) -> tuple[bool, str, dict[str, Any]]:
            status, _ = stack.request("POST", "/api/v1/datasets/ds-ml/models", request_id=request_id)
            return status == 201, f"HTTP {status}", {}

        def ml_job(heavy: Any) -> dict[str, Any]:
            job_id = str(uuid.uuid4())
            return {"id": job_id, "status": stack.job(job_id)}

        for name, function in (("smoke", quick), ("prediction_cache", quick), ("adversarial_spreadsheets", quick),
                               ("mixed_spreadsheet_at_the_limit", quick), ("mlflow_check", quick)):  # fmt: skip
            self.patch.setattr(mb, name, function)
        for name, function in (("setup", setup), ("upload_max", lambda heavy, name: (True, f"{name}: 201", {})),
                               ("query_max", query_max), ("train_max", train_max), ("_ml_job", ml_job),
                               ("alone", lambda heavy: (True, "alone", {"latency": latency})),
                               ("concurrent", lambda heavy: (True, "concurrent", {
                                   "ratios": dict.fromkeys(mb.Heavy.OPERATIONS, 1.2), "queue_wait_seconds": {},
                                   "latency": latency, "active_ratios": dict.fromkeys(mb.Heavy.OPERATIONS, 1.3)}))):
            self.patch.setattr(mb.Heavy, name, function)

    def args(self, out: Path, **extra: Any) -> argparse.Namespace:
        return argparse.Namespace(release=str(self.release), out=str(out), label="contract", idle_seconds=6, **extra)

    def collect(self, out: Path, drills: bool = True) -> Path:
        """`run`, then `drills`, `browser` and the operator's three steps, as the runbook orders them."""
        out.mkdir(parents=True)
        assert acceptance.cmd_run(self.args(out)) == 0
        if drills:
            acceptance.cmd_drills(self.args(out))
            assert acceptance.cmd_browser(self.args(out, network="ada_edge", base_url="http://frontend:8080")) == 0
            for item in acceptance.MANUAL_ITEMS:
                acceptance.cmd_record(self.args(out, item=item, passed="yes", detail=f"{item}: as the runbook says"))
        return out

    def close(self) -> None:
        self.stack.close()
        self.patch.undo()


def _evaluate(out: Path) -> dict[str, Any]:
    acceptance.cmd_evaluate(argparse.Namespace(out=str(out)))
    return dict(json.loads((out / "acceptance.json").read_text()))


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    built = World(tmp_path_factory.mktemp("world"))
    yield built
    built.close()


@pytest.fixture(scope="module")
def collected(world: World) -> Path:
    return world.collect(world.root / "acceptance" / "a1")


# --- a complete collection: the evaluator passes it, and it is what the evaluator expects ----------


def test_a_complete_collection_passes_the_evaluator(collected: Path) -> None:
    result = _evaluate(collected)
    print(json.dumps({"criteria": result["criteria"], "measured": result["measured"]}, indent=1))  # with -s

    assert result["passed"], result["why"]
    assert result["measured"]["capacity"] == {k: int(v) for k, v in CAPACITY.items()}


def test_the_collection_holds_the_complete_workload_manifest(collected: Path) -> None:
    report = json.loads((collected / "report.json").read_text())

    run = json.loads((collected / "acceptance-run.json").read_text())

    assert [(p["name"], p["group"]) for p in report["phases"]] == list(acceptance.REQUIRED_PHASES)
    assert acceptance._manifest(report["phases"], run["since"], run["until"])[1] == []


def test_the_collection_records_the_runtime_settings_and_release_identity(collected: Path, world: World) -> None:
    run = json.loads((collected / "acceptance-run.json").read_text())

    for service in ("api", "worker"):
        entry = run["configuration"]["runtime"][service]
        assert entry["source"] == acceptance.RUNTIME_SOURCE and entry["container"] == world.stack.ids[service]
        assert entry["image"] == IMAGES["ADA_BACKEND_IMAGE"] and entry["image_id"] == world.stack.image_ids["api"]
        assert entry["settings"] == {k: int(v) for k, v in CAPACITY.items()}  # read by the app's own get_settings()
    assert run["configuration_at_end"] == run["configuration"]
    assert run["release"] == run["release_at_end"] and acceptance._release_problems(run["release"]) == []
    assert run["release"]["host_digest"] == DIGESTS["host"]
    drills = json.loads((collected / "acceptance-drills.json").read_text())
    assert drills["lease_seconds"] == 5 and acceptance._runtime_identity(drills["configuration"]) == \
        acceptance._runtime_identity(run["configuration"])


def test_the_collection_s_telemetry_is_one_ordered_series_covering_the_run_and_the_overlap(collected: Path) -> None:
    run = json.loads((collected / "acceptance-run.json").read_text())
    phases = json.loads((collected / "report.json").read_text())["phases"]
    hosts, problems = acceptance.read_samples(collected / "samples.jsonl")
    series, invalid = acceptance._host_series(hosts, run["since"], run["until"])
    times = [h["t"] for h in series]
    window = next(p for p in phases if p["name"] == "heavy: combined maximum")["overlap"]["window"]

    assert problems == [] and invalid == [] and times == sorted(set(times))
    assert acceptance._coverage(times, phases[0]["start"], phases[-1]["end"], acceptance.MIN_SAMPLES_PER_SECOND) is None
    assert acceptance._coverage(times, *window, acceptance.MIN_WINDOW_SAMPLES_PER_SECOND, minimum=3) is None
    assert acceptance._swap_in_rate(series) is not None


def test_the_collection_has_the_exact_schema_and_every_drill_and_operator_step(collected: Path) -> None:
    report = json.loads((collected / "report.json").read_text())
    drills = json.loads((collected / "acceptance-drills.json").read_text())
    manual = json.loads((collected / "acceptance-manual.json").read_text())
    overlap = next(p for p in report["phases"] if p["name"] == "heavy: combined maximum")["overlap"]

    assert acceptance._counter_problems(report) == []
    assert report["oom_events"] == dict.fromkeys(SERVICES, 0) and report["oom_killed"] == dict.fromkeys(SERVICES, False)
    assert overlap["expected"] == overlap["peaks"] == {"upload": 1, "query": 2, "training": 1}
    assert overlap["model_loads_wanted"] == overlap["model_loads_peak_in_window"] == 2
    assert all(drills[name] for name in acceptance.REQUIRED_DRILLS)
    assert all(not acceptance._drill_problems(name, drills[name], 5) for name in acceptance.REQUIRED_DRILLS)
    assert set(manual) == set(acceptance.MANUAL_ITEMS)


# --- an incomplete collection fails ------------------------------------------------------------------


def _copy_run(collected: Path, out: Path) -> Path:
    out.mkdir(parents=True)
    for name in ("report.json", "samples.jsonl", "acceptance-run.json", "acceptance-browser.json"):
        shutil.copy(collected / name, out / name)
    return out


def test_operator_steps_not_recorded_fail_a9(collected: Path, world: World) -> None:
    out = _copy_run(collected, world.root / "acceptance" / "no-manual")
    shutil.copy(collected / "acceptance-drills.json", out)

    result = _evaluate(out)

    assert [name.split(" ", 1)[0] for name, ok in result["criteria"].items() if not ok] == ["A9"]
    assert all(any(f"operator step {item} missing" in why for why in result["why"]["A9"]) for item in acceptance.MANUAL_ITEMS)


def test_drills_that_could_not_read_the_dead_holder_s_lease_fail_a9(collected: Path, world: World) -> None:
    out = _copy_run(collected, world.root / "acceptance" / "lease-unread")
    shutil.copy(collected / "acceptance-manual.json", out)
    world.stack.killed_at, world.stack.lease_unreadable_after_kill = None, True  # unreadable once the API is killed
    try:
        acceptance.cmd_drills(world.args(out))
    finally:
        world.stack.lease_unreadable_after_kill = False
        world.stack.killed_at = None

    result = _evaluate(out)

    assert [name.split(" ", 1)[0] for name, ok in result["criteria"].items() if not ok] == ["A9"]
    assert any("api_killed: the dead holder's lease was not recorded" in why for why in result["why"]["A9"])


def test_a_run_whose_sampler_died_fails_a0(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.stack.sampler_lifetime = 4.0
    try:
        out = world.collect(tmp_path / "acceptance" / "a1", drills=False)
    finally:
        world.close()

    result = _evaluate(out)

    assert any("host samples do not cover the measured run" in why for why in result["why"]["A0"])
    assert "the benchmark's telemetry is incomplete" in result["why"]["A0"]


@pytest.mark.parametrize(("stack", "reason"), [
    ({"worker_settings": {"ADMISSION_TRAINING_SLOTS": "2"}},
     "worker runs ADMISSION_TRAINING_SLOTS=2, the release's settings file sets 1"),
    ({"everywhere": {"ML_MAX_MODEL_LOADS": "17"}}, "ML_MAX_MODEL_LOADS is 17, not a whole number from 1 to 16"),
])  # fmt: skip
def test_a_runtime_configuration_that_cannot_be_bound_is_refused_before_anything_runs(
        tmp_path: Path, stack: dict[str, Any], reason: str) -> None:  # fmt: skip
    world = World(tmp_path, **stack)
    out = tmp_path / "acceptance" / "a1"
    out.mkdir(parents=True)
    try:
        with pytest.raises(SystemExit) as refused:
            acceptance.cmd_run(world.args(out))
    finally:
        world.close()

    assert "refused before anything ran" in str(refused.value) and reason in str(refused.value)
    assert list(out.iterdir()) == [] and world.stack.logs == []  # no sample, no workload
