"""A fake host for the host scripts, starting empty: only what the user data writes exists.

Run in the backend dev image (Linux, sh, flock, pytest, boto3), from the repository root:

    docker run --rm --user 0 --network none -v "$PWD:/repo:ro" -w /repo ai-data-analyst-backend:dev \
        python -m pytest -q -p no:cacheprovider infrastructure/aws/tests

Everything happens under the test's temporary folder; nothing runs Docker, AWS or systemd.
The stubs keep state, so the scripts meet the consequences of what they did:

- iptables keeps its rules (the real ada-imds-guard script applies and checks them);
- docker keeps which release each service's container runs and whether it runs; it answers
  health, the admission tool (drained only when no API or worker container runs) and the
  IMDS probes from that state, and writes a VIOLATION line when a container starts without
  the IMDS guard or without /run/ada, or when API and worker containers of two releases run
  at the same time;
- systemctl records units; flock is the real one; ada-install-bundle is the real script,
  unpacking a bundle laid out as host-bundle.Dockerfile lays it out.

Failures are injected by matching a call: STUB_FAIL (the call fails), STUB_KILL_ON (the
calling script and everything it started are killed there, as an interrupted SSM command or a
power cut would),
STUB_PARTIAL_UP (an `up` starts one service, then fails).
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

AWS = Path(__file__).resolve().parents[1]
REPO = AWS.parents[1]
BIN = AWS / "bin"
OLD = "sha-" + "1" * 40
NEW = "sha-" + "2" * 40
REGISTRY = "123456789012.dkr.ecr.eu-central-1.amazonaws.com"
LONG_RUNNING = ["postgres", "redis", "mlflow", "api", "worker", "frontend"]


def digests(seed: str) -> str:
    """host,backend,frontend,mlflow digests of a release."""
    return ",".join(f"sha256:{(seed + str(i)) * 32}"[:71] for i in range(4))


DOCKER = r'''#!/usr/bin/env python3
import json, os, re, shutil, signal, sys
from pathlib import Path

state_dir = Path(os.environ["STUB_STATE"])
log = Path(os.environ["STUB_LOG"])
LONG = ["postgres", "redis", "mlflow", "api", "worker", "frontend"]
args = sys.argv[1:]
tag, rest = "", []
if args and args[0] == "compose":
    i = 1
    while i < len(args):  # compose's own options, up to its command
        if args[i] in ("-p", "--env-file", "--profile"):
            i += 2
        elif args[i] == "-f":
            tag = Path(args[i + 1]).parent.name
            i += 2
        else:
            rest = args[i:]  # the command and its arguments (psql's -f among them)
            break
    line = f"{tag}|{' '.join(rest)}"
else:
    rest = args
    line = "docker|" + " ".join(args)
with log.open("a") as f:
    f.write(line + "\n")
env = os.environ.get
if env("STUB_KILL_ON") and re.search(env("STUB_KILL_ON"), line):
    os.killpg(os.getpgid(0), signal.SIGKILL)  # the deployment dies here, with everything it ran
if env("STUB_FAIL") and re.search(env("STUB_FAIL"), line):
    sys.exit(1)

path = state_dir / "docker.json"
state = json.loads(path.read_text()) if path.exists() else {"services": {}}
services = state["services"]

def save():
    path.write_text(json.dumps(state))

def violation(message):
    with log.open("a") as f:
        f.write("VIOLATION|" + message + "\n")

def guard_ok():
    rules = state_dir / "iptables.json"
    raw = json.loads(rules.read_text()).get("raw", {}) if rules.exists() else {}
    return ("-d 169.254.169.254/32 -j ADA-IMDS" in raw.get("PREROUTING", [])
            and raw.get("ADA-IMDS", [])[:2] == ["-s 10.90.2.0/24 -i ada-app -j RETURN", "-j DROP"])

def start(service, release):
    if not guard_ok():
        violation(f"{service} of {release} started without the IMDS guard")
    if not (Path(os.environ["ADA_RUN"]) / "config.env").exists():
        violation(f"{service} of {release} started without /run/ada")
    services[service] = {"tag": release, "running": True, "stopped_by_user": False}
    tags = {s["tag"] for name, s in services.items() if name in ("api", "worker") and s["running"]}
    if len(tags) > 1:
        violation(f"API and worker of two releases at once: {sorted(tags)}")
    save()

def running(service):
    s = services.get(service)
    return bool(s and s["running"])

def words():
    return [w for w in rest if not w.startswith("-")]

if args and args[0] == "daemon-stop":  # the daemon is not running (power off, or it did not start)
    state["daemon"] = "down"
    save()
    sys.exit(0)
if state.get("daemon") == "down" and not (args and args[0] == "daemon-start"):
    print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", file=sys.stderr)
    sys.exit(1)
if args and args[0] == "daemon-start":  # Docker starting: it restarts what it was running
    state["daemon"] = "up"
    for service in LONG:
        s = services.get(service)
        if s and s.get("was_running") and not s.get("stopped_by_user"):
            s.pop("was_running")
            start(service, s["tag"])
    save()
    sys.exit(0)

if not tag:  # plain docker
    if rest[:1] == ["ps"]:  # docker ps -q --filter label=com.docker.compose.project=ada
        for name, s in services.items():
            if s["running"]:
                print(f"{name}-id")
        sys.exit(0)
    if rest[:1] == ["stop"]:  # docker stop <ids>: every one of them stops, unless STUB_STOP_LEAVES names one
        for cid in rest[1:]:
            name = cid.removesuffix("-id")
            if name in services and name != env("STUB_STOP_LEAVES"):
                services[name]["running"] = False
                services[name]["stopped_by_user"] = True
        save()
        sys.exit(0)
    if rest[:1] == ["network"] and rest[1:2] == ["inspect"]:
        sys.exit(1 if env("STUB_IMDS") == "no-network" else 0)
    if rest[:1] == ["run"] and "--network" in rest:  # a denied IMDS probe: it ran, and reached nothing
        if env("STUB_IMDS") == "broken":
            sys.exit(125)  # the container never started (no image, no network)
        reached = env("STUB_IMDS") == "leak"
        print(json.dumps({"ran": True, "reached": reached, "answered": reached}))
        sys.exit(0)
    if rest[:1] == ["create"]:
        print("cid-0123")
    if rest[:1] == ["cp"]:
        shutil.copytree(env("STUB_BUNDLE"), rest[2], dirs_exist_ok=True)
    sys.exit(0)

command = rest[0] if rest else ""
if command == "up":
    wanted = [w for w in words()[1:]] or LONG
    if env("STUB_PARTIAL_UP") and re.search(env("STUB_PARTIAL_UP"), line):
        start(env("STUB_PARTIAL_SERVICE", "worker"), tag)  # one service came up, then it failed
        sys.exit(1)
    for service in [s for s in LONG if s in wanted]:
        start(service, tag)
    sys.exit(0)
if command in ("stop", "kill"):
    for service in words()[1:] or list(services):
        if service in services:
            services[service]["running"] = False
            services[service]["stopped_by_user"] = True
    save()
    sys.exit(0)
if command == "ps":
    if "--format" in rest and "Image" in rest[rest.index("--format") + 1]:
        s = services.get(rest[-1])
        if s and s["running"]:  # the image the release that started it names
            release_env = Path(os.environ["ADA_ROOT"]) / "releases" / s["tag"] / "release.env"
            names = dict(l.split("=", 1) for l in release_env.read_text().splitlines() if "=" in l)
            key = {"api": "ADA_BACKEND_IMAGE", "worker": "ADA_BACKEND_IMAGE",
                   "frontend": "ADA_FRONTEND_IMAGE", "mlflow": "ADA_MLFLOW_IMAGE"}.get(rest[-1])
            print(names.get(key, "postgres-or-redis") if key else "pinned-in-compose")
    elif "--format" in rest:
        print("running healthy" if running(rest[-1]) else "exited")
    else:
        for name, s in services.items():
            print(name, s["tag"], "running" if s["running"] else "exited")
    sys.exit(0)
def pg_phase(ask=True):
    """The official postgres image on an empty volume (STUB_PG_PHASES="init:3,shutdown:2"): its
    init server (socket only, the init scripts' marker already there) for the first 3 calls
    into the container, then 2 while it stops, then the final server. wait-final-server.sh
    returns once the final server is up (its own loop: test_wait_final_server.py)."""
    if not env("STUB_PG_PHASES") or (state_dir / "pg-final").exists():
        return "final"
    calls = state_dir / "pg-calls"
    seen = (int(calls.read_text()) if calls.exists() else 0) + (1 if ask else 0)
    calls.write_text(str(seen))
    for part in env("STUB_PG_PHASES").split(","):
        name, count = part.split(":")
        if seen <= int(count):
            return name
        seen -= int(count)
    return "final"

if command == "run" and "admission_status" in rest:
    if "wait-drained" in rest:
        busy = [s for s in ("api", "worker") if running(s)]
        print(json.dumps({"drained": not busy}))
        sys.exit(1 if busy else 0)
    print(json.dumps({"kinds": {}, "drained": True, "open": True, "legacy_keys": []}))
    sys.exit(0)
if command == "run" and "migrate" in rest and pg_phase(ask=False) != "final":
    violation("the migrations ran before the final PostgreSQL server was up")
    sys.exit(1)  # over TCP: nothing listens yet
if command == "exec" and rest[1:3] == ["-T", "postgres"]:
    joined = " ".join(rest)
    if "wait-final-server.sh" in joined:
        if env("STUB_PG_FINAL") == "never":
            sys.stderr.write(f"the final PostgreSQL server was not up within {rest[-1]} s (last seen: only the "
                             "image's init server answers (on its socket, not over TCP))\n")
            sys.exit(1)
        (state_dir / "pg-final").write_text("")
        print("the final PostgreSQL server is up (listen_addresses *)")
        sys.exit(0)
    phase = pg_phase()
    if phase == "shutdown":
        sys.stderr.write("psql: error: connection to server on socket failed: FATAL:  the database system is shutting down\n")
        sys.exit(2)
    if phase == "init" and ("shobj_description" in joined or "check-setup.sql" in joined):
        violation(f"the database was checked on the image's init server: {joined[:60]}")
        if "check-setup.sql" in joined:  # its production.conf is not read yet (the include comes after its start)
            print("production.conf is not in effect")
            sys.exit(0)
if command == "exec":
    joined = " ".join(rest)
    if "backup.sh /backups" in joined:
        print("backup /backups/ada-20261022T030000Z-0a1b2c.dump (10 bytes, 6 tables)")
        print("backup /backups/mlflow-20261022T030000Z-0a1b2c.dump (10 bytes, 59 tables)")
    elif "shobj_description" in joined:  # the init script's completion marker
        calls = state_dir / "marker-calls"
        seen = int(calls.read_text()) + 1 if calls.exists() else 1
        calls.write_text(str(seen))
        late = int(env("STUB_DB_MARKER_AFTER", "0"))
        marker = env("STUB_DB_MARKER", "ada: initialised by production/01-roles-and-databases.sh")
        print(marker if seen > late else "")
    elif "-f /scripts/check-setup.sql" in joined:  # its problems, one per line (verify_database_setup.py runs it for real)
        for problem in filter(None, env("STUB_DB_PROBLEMS", "").split("|")):
            print(problem)
        if env("STUB_DB_CHECK_ERROR"):
            sys.stderr.write(env("STUB_DB_CHECK_ERROR") + "\n")
            sys.exit(3)  # psql with ON_ERROR_STOP
    elif "admission_status status" in joined:
        print(json.dumps({"kinds": {}, "drained": True, "open": True, "legacy_keys": []}))
    elif "169.254.169.254" in joined:  # an allowed IMDS probe (api, worker): it ran, and got its answer
        service = "api" if " api " in f" {joined} " else "worker"
        if not running(service):
            sys.exit(1)  # no such container to run it in
        answered = env("STUB_IMDS") != "blocked"
        print(json.dumps({"ran": True, "reached": answered, "answered": answered}))
    sys.exit(0)
sys.exit(0)
'''

IPTABLES = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

state_dir = Path(os.environ["STUB_STATE"])
with Path(os.environ["STUB_LOG"]).open("a") as f:
    f.write("iptables|" + " ".join(sys.argv[1:]) + "\n")
if os.environ.get("STUB_IPTABLES_FAIL") and re.search(os.environ["STUB_IPTABLES_FAIL"], " ".join(sys.argv[1:])):
    sys.exit(1)
path = state_dir / "iptables.json"
tables = json.loads(path.read_text()) if path.exists() else {}
args = sys.argv[1:]
table = "filter"
if args[:1] == ["-t"]:
    table, args = args[1], args[2:]
chains = tables.setdefault(table, {"raw": {"PREROUTING": [], "OUTPUT": []}}.get(table, {"INPUT": [], "FORWARD": [], "OUTPUT": []}))
op, chain, rule = args[0], args[1], args[2:]
builtin = chain in ("PREROUTING", "OUTPUT", "INPUT", "FORWARD", "POSTROUTING")
if op == "-N":
    if chain in chains:
        sys.exit(1)
    chains[chain] = []
elif op == "-S":
    if chain not in chains:
        sys.exit(1)
    print(f"-P {chain} ACCEPT" if builtin else f"-N {chain}")
    for r in chains[chain]:
        print(f"-A {chain} {r}")
    sys.exit(0)
else:
    if chain not in chains:
        sys.exit(1)
    position = None
    if op == "-I" and rule and rule[0].isdigit():
        position, rule = int(rule[0]) - 1, rule[1:]
    text = " ".join(rule)
    if op == "-C":
        sys.exit(0 if text in chains[chain] else 1)
    if op == "-A":
        chains[chain].append(text)
    elif op == "-I":
        chains[chain].insert(position or 0, text)
    elif op == "-D":
        if text not in chains[chain]:
            sys.exit(1)
        chains[chain].remove(text)
    elif op == "-F":
        chains[chain] = []
path.write_text(json.dumps(tables))
'''

SYSTEMCTL = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
with Path(os.environ["STUB_LOG"]).open("a") as f:
    f.write("systemctl|" + " ".join(sys.argv[1:]) + "\n")
if os.environ.get("STUB_SYSTEMCTL_FAIL") and re.search(os.environ["STUB_SYSTEMCTL_FAIL"], " ".join(sys.argv[1:])):
    sys.exit(1)
if os.environ.get("STUB_KILL_ON") and re.search(os.environ["STUB_KILL_ON"], "systemctl|" + " ".join(sys.argv[1:])):
    import signal
    os.killpg(os.getpgid(0), signal.SIGKILL)
path = Path(os.environ["STUB_STATE"]) / "systemd.json"
state = json.loads(path.read_text()) if path.exists() else {"enabled": [], "started": []}
action, units = sys.argv[1], sys.argv[2:]
key = {"enable": "enabled", "start": "started", "restart": "started"}.get(action)
if key:
    state[key] = sorted(set(state[key]) | set(units))
path.write_text(json.dumps(state))
'''

SH_STUBS = {
    "curl": r"""#!/bin/sh
printf 'curl|%s\n' "$*" >> "$STUB_LOG"
# Answers as the running stack would: nothing when the API or the frontend container is down;
# 502 through the proxy when the running API is the release named STUB_BAD_RELEASE.
python3 - "$*" <<'EOF'
import json, os, sys
from pathlib import Path
path = Path(os.environ["STUB_STATE"]) / "docker.json"
services = json.loads(path.read_text())["services"] if path.exists() else {}
up = lambda s: services.get(s, {}).get("running")
if not (up("api") and up("frontend")):
    sys.exit(7)
bad = services["api"]["tag"] == os.environ.get("STUB_BAD_RELEASE")
if "http_code" in sys.argv[1]:
    print("502" if bad else "401", end="")
sys.exit(22 if bad and "/ready" in sys.argv[1] else 0)
EOF
""",
    "aws": r"""#!/bin/sh
printf 'aws|%s\n' "$*" >> "$STUB_LOG"
case "$*" in
  *get-login-password*) echo pw; exit 0 ;;
  *get-parameters-by-path*)
    [ -n "${STUB_PARAMS:-}" ] || { echo "An error occurred (AccessDeniedException)" >&2; exit 254; }
    cat "$STUB_PARAMS" ;;
esac
exit "${STUB_AWS_EXIT:-0}"
""",
    "agent-ctl": r"""#!/bin/sh
printf 'agent|%s\n' "$*" >> "$STUB_LOG"
""",
}

PARAMS = {
    "secret/postgres_password": "a" * 48, "secret/migrator_password": "b" * 48,
    "secret/app_password": "c" * 48, "secret/mlflow_password": "d" * 48,
    "secret/jwt_secret": "e" * 64, "secret/redis_password": "f" * 48,
    "config/app_bucket": "ada-acceptance-app-123", "config/backup_bucket": "ada-acceptance-backups-123",
    "config/log_group": "/ada/acceptance/containers", "config/registry": REGISTRY,
}  # fmt: skip


def unit_fields(path: Path) -> dict[str, list[str]]:
    """A unit file's settings (repeated keys kept in order; space-separated lists split)."""
    fields: dict[str, list[str]] = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            fields.setdefault(key.strip(), []).append(value.strip())
    return fields


def unit_commands(path: Path) -> list[str]:
    fields = unit_fields(path)
    return fields.get("ExecStartPre", []) + fields.get("ExecStart", [])


# Docker's own unit, as Amazon Linux's docker package ships it (the parts that order it).
DOCKER_UNIT = {"After": ["network-online.target docker.socket firewalld.service containerd.service"]}


def boot_order(directories: list[Path]) -> list[str]:
    """The start order systemd derives from After= and Before= for the units that start the stack
    at boot: ada-secrets, docker (with the ADA drop-in), ada-stack."""
    units = {"docker.service": {k: list(v) for k, v in DOCKER_UNIT.items()}}
    for directory in directories:
        for path in directory.glob("*.service"):
            units[path.name] = unit_fields(path)
    dropin = unit_fields(AWS / "host" / "docker-ada.conf")
    units["docker.service"].setdefault("After", []).extend(dropin.get("After", []))
    names = ["ada-secrets.service", "docker.service", "ada-stack.service"]
    after: dict[str, set[str]] = {name: set() for name in names}
    for name in names:
        for other in " ".join(units[name].get("After", [])).split():
            if other in after:
                after[name].add(other)
        for other in " ".join(units[name].get("Before", [])).split():
            if other in after:
                after[other].add(name)
    order: list[str] = []
    while len(order) < len(names):
        ready = sorted(n for n in names if n not in order and after[n] <= set(order))
        assert ready, f"an ordering cycle among {names}"
        order.append(ready[0])
    return order


def build_bundle(dest: Path) -> Path:
    """The host bundle's /bundle, built from host-bundle.Dockerfile's own COPY lines: exactly what
    the image holds, nothing a test would add (a file the Dockerfile forgets is missing here too,
    and a source the dockerignore allowlist leaves out is refused)."""
    allowed = [line[1:].rstrip("/") for line in (AWS / "host-bundle.Dockerfile.dockerignore").read_text().splitlines()
               if line.startswith("!")]  # fmt: skip
    for line in (AWS / "host-bundle.Dockerfile").read_text().splitlines():
        if not line.startswith("COPY "):
            continue
        words = [w for w in line.split()[1:] if not w.startswith("--")]
        *sources, target = words
        for source in sources:
            assert any(source.rstrip("/") == a or source.startswith(a + "/") for a in allowed), \
                f"{source} is not in the bundle's dockerignore allowlist"
            origin = REPO / source
            to = dest / target.removeprefix("/bundle/") if not target.endswith("/") else dest / target.removeprefix(
                "/bundle/") / ("" if source.endswith("/") else origin.name)
            if origin.is_dir():
                shutil.copytree(origin, to, dirs_exist_ok=True)
            else:
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(origin, to)
    for script in dest.rglob("*.sh"):
        script.chmod(0o755)
    return dest


class Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.stubs = root / "stubs"
        self.stub_state = root / "stub-state"
        self.log = root / "calls.log"
        self.instance_env = root / "etc" / "instance.env"
        self.state = root / "state"
        self.run_dir = root / "run"
        self.opt = root / "opt"
        self.releases = self.opt / "releases"
        self.systemd = root / "systemd"
        for directory in (self.stubs, self.stub_state, self.systemd, self.instance_env.parent, root / "bundle"):
            directory.mkdir()
        bundle = build_bundle(root / "bundle")
        for name, text in {"docker": DOCKER, "iptables": IPTABLES, "systemctl": SYSTEMCTL, **SH_STUBS}.items():
            path = self.stubs / name
            path.write_text(text)
            path.chmod(0o755)
        # The host-level scripts, as the user data installs them.
        for name, source in (("ada-imds-guard", "ada-imds-guard.sh"), ("ada-secrets-gate", "ada-secrets-gate.sh"),
                             ("ada-install-bundle", "ada-install-bundle.sh")):  # fmt: skip
            shutil.copy(AWS / "host" / source, self.stubs / name)
            (self.stubs / name).chmod(0o755)
        # What the user data writes: the marker of an ADA host, and nothing else.
        self.instance_env.write_text(f"ADA_ENVIRONMENT=acceptance\nAWS_REGION=eu-central-1\nADA_REGISTRY={REGISTRY}\n")
        self.log.touch()
        self.params = root / "params.txt"
        self.params.write_text("".join(f"/ada/acceptance/{k}\t{v}\n" for k, v in PARAMS.items()))
        self.env: dict[str, str] = {
            "PATH": f"{self.stubs}:{os.environ['PATH']}",
            "STUB_LOG": str(self.log),
            "STUB_STATE": str(self.stub_state),
            "STUB_BUNDLE": str(bundle),
            "STUB_PARAMS": str(self.params),  # init-secrets.sh ran (the owner's step at G2)
            "ADA_ROOT": str(self.opt),
            "ADA_STATE": str(self.state),
            "ADA_RUN": str(self.run_dir),
            "ADA_INSTANCE_ENV": str(self.instance_env),
            "ADA_LOG": str(root / "log"),
            "ADA_LOCK_DIR": str(root / "lock"),
            "ADA_SYSTEMD_DIR": str(self.systemd),
            "ADA_AGENT_CONFIG": str(root / "agent.json"),
            "ADA_AGENT_CTL": str(self.stubs / "agent-ctl"),
            "ADA_IMDS_GUARD": str(self.stubs / "ada-imds-guard"),
            "ADA_IPTABLES": str(self.stubs / "iptables"),
        }

    # --- what the host goes through ----------------------------------------------------------

    def host_path(self, command: str) -> str:
        """A unit's command line with the host's paths mapped into this fake host."""
        return command.replace("/opt/ada", str(self.opt)).replace("/usr/local/sbin/", f"{self.stubs}/")

    def start_docker(self) -> subprocess.CompletedProcess[str]:
        """systemctl start docker: every ExecStartPre of the real drop-in, in order (a failure keeps
        Docker down), then the daemon restarts what it ran."""
        for command in unit_fields(AWS / "host" / "docker-ada.conf")["ExecStartPre"]:
            program, *args = self.host_path(command).split()
            step = subprocess.run(["sh", program, *args], capture_output=True, text=True, env=self.env)
            if step.returncode != 0:
                subprocess.run([str(self.stubs / "docker"), "daemon-stop"], env=self.env, capture_output=True)
                return step  # fail closed: Docker does not start
        return subprocess.run([str(self.stubs / "docker"), "daemon-start"], capture_output=True, text=True,
                              env=self.env)  # fmt: skip

    def boot(self) -> list[str]:
        """A boot after a power-off, unit by unit in the order systemd derives from the real unit
        files (ada-secrets, Docker with its drop-in, ada-stack): what ran, and its outcome."""
        outcome = []
        failed: set[str] = set()
        for unit in boot_order([AWS / "systemd", AWS / "host"]):
            path = AWS / "systemd" / unit
            required = " ".join(unit_fields(path).get("Requires", [])).split() if path.exists() else []
            if (self.systemd / unit).exists() and failed & set(required):
                outcome.append(f"{unit}=failed")  # a dependency failed: systemd does not run it
                failed.add(unit)
                continue
            if unit == "docker.service":
                result = self.start_docker()
            elif (self.systemd / unit).exists():  # installed by a release (install-host.sh)
                commands = unit_commands(self.systemd / unit)
                result = None
                for command in commands:
                    program, *args = self.host_path(command).split()
                    result = subprocess.run(["sh", program, *args], capture_output=True, text=True,
                                            env=self.env, timeout=60)  # fmt: skip
                    if result.returncode != 0:
                        break
            else:
                continue
            ok = result is not None and result.returncode == 0
            outcome.append(f"{unit}={'ok' if ok else 'failed'}")
            if not ok:
                failed.add(unit)
        return outcome

    def install(self, tag: str, seed: str | None = None) -> subprocess.CompletedProcess[str]:
        """ada-install-bundle, as the deploy document runs it."""
        return subprocess.run(["sh", str(self.stubs / "ada-install-bundle"), tag, digests(seed or tag[4])],
                              capture_output=True, text=True, env=self.env, timeout=60)  # fmt: skip

    def reboot(self, clean: bool = False) -> None:
        """Power off: tmpfs (/run/ada, the lock) and the firewall rules are gone; containers that
        ran come back with Docker unless they were stopped (a clean shutdown stops them)."""
        shutil.rmtree(self.run_dir, ignore_errors=True)
        shutil.rmtree(self.root / "lock", ignore_errors=True)
        (self.stub_state / "iptables.json").unlink(missing_ok=True)
        path = self.stub_state / "docker.json"
        if path.exists():
            state = json.loads(path.read_text())
            state["daemon"] = "down"  # until Docker's unit starts it again
            for service in state["services"].values():
                if service["running"] and not clean:
                    service["was_running"] = True
                if clean and service["running"]:
                    service["stopped_by_user"] = True
                service["running"] = False
            path.write_text(json.dumps(state))

    def run(self, script: str, *args: str, release: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        directory = (self.releases / release / "bin") if release else BIN
        # In a session of its own: an interruption (STUB_KILL_ON) kills the script's whole tree,
        # as a timed-out SSM command or a power cut would, and nothing else.
        return subprocess.run(["sh", str(directory / script), *args], capture_output=True, text=True,
                              env={**self.env, **env}, timeout=60, start_new_session=True)  # fmt: skip

    # --- what can be observed ----------------------------------------------------------------

    def committed(self) -> tuple[str, str]:
        path = self.state / "release"
        if not path.exists():
            return "", ""
        values = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
        return values.get("current", ""), values.get("previous", "")

    def journal(self) -> dict[str, str]:
        path = self.state / "switch"
        return dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}

    def containers(self) -> dict[str, tuple[str, bool]]:
        path = self.stub_state / "docker.json"
        services = json.loads(path.read_text())["services"] if path.exists() else {}
        return {name: (s["tag"], s["running"]) for name, s in services.items()}

    def rules(self) -> dict[str, list[str]]:
        path = self.stub_state / "iptables.json"
        return json.loads(path.read_text()).get("raw", {}) if path.exists() else {}

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def violations(self) -> list[str]:
        return [line for line in self.calls() if line.startswith("VIOLATION|")]

    def compose_calls(self) -> list[str]:
        return [line for line in self.calls() if line.split("|", 1)[0].startswith("sha-")]

    def events(self) -> list[str]:
        path = self.root / "log" / "host-events.log"
        return [line.split(" ada-event ", 1)[1] for line in path.read_text().splitlines()] if path.exists() else []

    def current_link(self) -> str:
        link = self.opt / "current"
        return os.readlink(link) if link.is_symlink() else ""


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


@pytest.fixture
def running(host: Host) -> Host:
    """A host where OLD was bootstrapped (the first deployment) and runs."""
    assert host.start_docker().returncode == 0
    assert host.install(OLD).returncode == 0
    result = host.run("bootstrap.sh", "--tag", OLD, release=OLD)
    assert result.returncode == 0, result.stderr
    assert host.committed() == (OLD, "")
    return host
