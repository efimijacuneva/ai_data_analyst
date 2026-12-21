"""A fresh host, for real paths: the rendered user data, then the first deployment, then an
unclean reboot, in a throwaway container (validate.sh runs it; never on a workstation):

    docker run --rm --user 0 --network none -v "$PWD:/repo:ro" -w /repo ai-data-analyst-backend:dev \
        python infrastructure/aws/tests/fresh_host.py

Everything runs as on the instance (/etc/ada, /usr/local/sbin, /etc/systemd/system, /opt/ada,
/var/lib/ada, /run/ada, /run/lock), with the repository's own user data, host scripts, units and
release bundle. Stand-ins only for what a container cannot have: dnf, swap, the Compose plugin's
download, systemctl (it runs a unit's ExecStartPre and ExecStart lines, and Docker's drop-in
when Docker starts), Docker, AWS and iptables (the stateful stubs of conftest.py, which record
a VIOLATION when a container starts without the IMDS guard or without /run/ada, or when two
releases' API and worker run at once). What it cannot show is listed in docs/aws.md (the
pre-flight on the instance).
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import conftest as fake  # noqa: E402
from render_user_data import TEMPLATE, render  # noqa: E402

if not Path("/.dockerenv").exists() or os.geteuid() != 0:
    raise SystemExit("fresh_host.py writes to /etc, /opt and /usr/local: only as root in a throwaway container")

FAKEBIN = Path("/opt/fakebin")
STUB_STATE = Path("/var/tmp/stub-state")
LOG = Path("/var/tmp/calls.log")
TAG = fake.NEW

SYSTEMCTL = r'''#!/usr/bin/env python3
# systemctl, enough of it: units are recorded; `start` / `enable --now` of a unit runs its
# ExecStartPre and ExecStart lines; Docker runs its drop-ins' ExecStartPre, then restarts what ran.
import json, os, re, subprocess, sys
from pathlib import Path
log = Path(os.environ["STUB_LOG"])
with log.open("a") as f:
    f.write("systemctl|" + " ".join(sys.argv[1:]) + "\n")
state_path = Path(os.environ["STUB_STATE"]) / "systemd.json"
state = json.loads(state_path.read_text()) if state_path.exists() else {"enabled": [], "started": []}
args = [a for a in sys.argv[1:] if not a.startswith("--")]
action, units = args[0], args[1:]
now = "--now" in sys.argv
def fields(path):
    found = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            found.setdefault(key.strip(), []).append(value.strip())
    return found
def start(unit):
    if unit == "docker" or unit == "docker.service":
        for dropin in sorted(Path("/etc/systemd/system/docker.service.d").glob("*.conf")):
            for command in fields(dropin).get("ExecStartPre", []):
                if subprocess.run(command.split()).returncode != 0:
                    sys.exit(1)  # Docker does not start
        subprocess.run(["docker", "daemon-start"], check=True)
        return
    path = Path("/etc/systemd/system") / unit
    if path.exists():
        f = fields(path)
        for command in f.get("ExecStartPre", []) + f.get("ExecStart", []):
            if subprocess.run(command.split()).returncode != 0:
                sys.exit(1)
if action == "enable":
    state["enabled"] = sorted(set(state["enabled"]) | set(units))
if action in ("start", "restart") or (action == "enable" and now):
    for unit in units:
        if unit.endswith(".timer") or "events" in unit:
            continue  # timers and the event recorders: recorded, not run here
        start(unit)
    state["started"] = sorted(set(state["started"]) | set(units))
state_path.write_text(json.dumps(state))
'''

DNF = r'''#!/bin/sh
printf 'dnf|%s\n' "$*" >> "$STUB_LOG"
# What the packages leave that the host scripts use: the CloudWatch agent's folders and tool.
mkdir -p /opt/aws/amazon-cloudwatch-agent/etc /opt/aws/amazon-cloudwatch-agent/bin
printf '#!/bin/sh\nprintf "agent|%%s\\n" "$*" >> "$STUB_LOG"\n' > /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
chmod 0755 /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
'''

CURL = r'''#!/bin/sh
printf 'curl|%s\n' "$*" >> "$STUB_LOG"
out=""
case "$*" in
  *github.com/docker/compose/releases/*)
    for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done ;;
esac
if [ -n "$out" ]; then  # the Compose plugin's download
  printf '#!/bin/sh\necho %s\n' "'Docker Compose version v5.6.1 (stand-in)'" > "$out"
  exit 0
fi
exec /opt/fakebin/curl-http "$@"  # the stack's HTTP checks: answered from the docker stub's state
'''


def write(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def calls() -> list[str]:
    return LOG.read_text().splitlines()


def check(condition: bool, name: str, detail: str = "") -> None:
    if not condition:
        raise SystemExit(f"FAIL  {name}: {detail}")
    print(f"ok    {name}")


def run(command: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, env={**ENV, **env}, timeout=300)


FAKEBIN.mkdir(parents=True)
STUB_STATE.mkdir(parents=True)
LOG.touch()
for name, text in {"docker": fake.DOCKER, "iptables": fake.IPTABLES, "systemctl": SYSTEMCTL, "dnf": DNF,
                   "curl": CURL, "curl-http": fake.SH_STUBS["curl"], "aws": fake.SH_STUBS["aws"]}.items():  # fmt: skip
    write(FAKEBIN / name, text)
for name in ("mkswap", "swapon", "shutdown"):
    write(FAKEBIN / name, f'#!/bin/sh\nprintf "{name}|%s\\n" "$*" >> "$STUB_LOG"\n')
# dd: the swap file, empty (no gigabyte written in a test)
write(FAKEBIN / "dd", '#!/bin/sh\nprintf "dd|%s\\n" "$*" >> "$STUB_LOG"\n'
      'for a in "$@"; do case "$a" in of=*) : > "${a#of=}" ;; esac; done\n')
bundle = Path("/var/tmp/bundle")
bundle.mkdir()
fake.build_bundle(bundle)
params = Path("/var/tmp/params.txt")
params.write_text("".join(f"/ada/acceptance/{k}\t{v}\n" for k, v in fake.PARAMS.items()))
ENV = {**os.environ, "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "STUB_LOG": str(LOG), "STUB_STATE": str(STUB_STATE),
       "STUB_BUNDLE": str(bundle), "STUB_PARAMS": str(params), "ADA_RUN": "/run/ada", "ADA_ROOT": "/opt/ada"}  # fmt: skip

# --- 1. the user data, as cloud-init runs it ---------------------------------------------------
plugin = "#!/bin/sh\necho 'Docker Compose version v5.6.1 (stand-in)'\n".encode()
user_data = Path("/var/tmp/user-data.sh")
user_data.write_text(render(TEMPLATE.read_text(encoding="utf-8"), {"compose_sha256": hashlib.sha256(plugin).hexdigest()}))
first_boot = run(["bash", str(user_data)])
check(first_boot.returncode == 0, "the user data runs to the end", first_boot.stderr[-400:])
log = calls()
guard_applied = next(i for i, c in enumerate(log) if c.startswith("iptables|-t raw -I PREROUTING"))
docker_started = next(i for i, c in enumerate(log) if c == "docker|daemon-start")
check(guard_applied < docker_started, "the IMDS guard is applied (Docker's drop-in) before Docker first starts")
check(os.access("/usr/local/sbin/ada-imds-guard", os.X_OK) and os.access("/usr/local/sbin/ada-install-bundle", os.X_OK),
      "ada-imds-guard and ada-install-bundle are installed")  # fmt: skip
check(Path("/etc/ada/instance.env").read_text().startswith("ADA_ENVIRONMENT=acceptance"), "the host is marked")
check("ada-event host_ready" in Path("/var/log/ada/host-events.log").read_text(), "host_ready recorded")
check(not Path("/run/ada").exists() and not Path("/var/lib/ada/state/release").exists(),
      "no settings, secrets or release yet (the first deployment brings them)")  # fmt: skip

# --- 2. the first deployment: the deploy document's mode initial ------------------------------------
installed = run(["/usr/local/sbin/ada-install-bundle", TAG, fake.digests("2")])
check(installed.returncode == 0, "ada-install-bundle unpacks the release by digest", installed.stderr[-300:])
start = len(calls())
bootstrap = run(["sh", f"/opt/ada/releases/{TAG}/bin/bootstrap.sh", "--tag", TAG])
check(bootstrap.returncode == 0, "bootstrap.sh on the fresh host", bootstrap.stderr[-600:])
check(not any(c.startswith("VIOLATION|") for c in calls()), "no container without the guard or /run/ada")
check(os.readlink("/opt/ada/current") == f"/opt/ada/releases/{TAG}", "/opt/ada/current is the release")
check(Path("/var/lib/ada/state/release").read_text() == f"current={TAG}\nprevious=\n", "the state is committed")
units = {p.name for p in Path("/etc/systemd/system").glob("ada-*")}
check({"ada-secrets.service", "ada-stack.service", "ada-backup.timer", "ada-imds-guard.timer"} <= units,
      "the release's units and the host's guard timer are installed")  # fmt: skip
first_up = next(i for i, c in enumerate(calls()[start:]) if "|up -d --wait postgres redis" in c)
secrets = next(i for i, c in enumerate(calls()[start:]) if c.startswith("aws|ssm get-parameters-by-path"))
check(secrets < first_up, "secrets fetched before the first container")

# --- 3. an unclean reboot: tmpfs, the lock and the firewall rules are gone -------------------------
shutil.rmtree("/run/ada")
shutil.rmtree("/run/lock", ignore_errors=True)
(STUB_STATE / "iptables.json").unlink()
state = json.loads((STUB_STATE / "docker.json").read_text())
for service in state["services"].values():
    service["was_running"], service["running"] = service["running"], False
(STUB_STATE / "docker.json").write_text(json.dumps(state))
order = fake.boot_order([Path("/etc/systemd/system")])
check(order == ["ada-secrets.service", "docker.service", "ada-stack.service"], "the boot order", str(order))
for unit in order:
    result = run(["systemctl", "start", unit])
    check(result.returncode == 0, f"{unit} starts", result.stderr[-300:])
check(not any(c.startswith("VIOLATION|") for c in calls()), "after the reboot: no container without the guard or /run/ada")
running = json.loads((STUB_STATE / "docker.json").read_text())["services"]
check(all(s["running"] and s["tag"] == TAG for s in running.values()), "the release runs again")
print("fresh host: all checks passed")
