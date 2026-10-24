"""IMDS isolation at boot (conftest.py's fake host, and the real unit files and user data): no
container starts, or is restarted by Docker, before the guard's rules are in place, after any
boot; the guard fails closed, restores itself, and the probes tell an open metadata service
from a guarded one. What only a real instance can show (Docker's own ordering of its restarts,
the kernel's rules, the hop limit) is the pre-flight's (docs/runbook.md)."""

import re
import subprocess

from conftest import AWS, OLD, Host, boot_order, unit_fields
from render_user_data import TEMPLATE, render


def test_docker_waits_for_the_secrets_and_the_stack_for_both() -> None:
    order = boot_order([AWS / "systemd", AWS / "host"])

    assert order == ["ada-secrets.service", "docker.service", "ada-stack.service"]


def test_docker_applies_the_guard_before_every_start_and_fails_closed() -> None:
    dropin = unit_fields(AWS / "host" / "docker-ada.conf")
    stack = unit_fields(AWS / "systemd" / "ada-stack.service")

    assert dropin["ExecStartPre"] == ["/usr/local/sbin/ada-imds-guard apply", "/usr/local/sbin/ada-secrets-gate"]
    assert dropin["ExecStartPost"] == ["/usr/local/sbin/ada-imds-guard check"]
    assert stack["ExecStartPre"] == ["/usr/local/sbin/ada-imds-guard check"]
    assert "ada-imds-guard.service" not in " ".join(stack.get("Requires", []) + stack.get("After", []))
    assert not (AWS / "systemd" / "ada-imds-guard.service").exists()  # no release-level guard after Docker


def test_the_user_data_puts_the_guard_in_place_before_docker_first_starts() -> None:
    rendered = render(TEMPLATE.read_text(encoding="utf-8"))
    lines = rendered.splitlines()

    def at(pattern: str) -> int:
        return next(i for i, line in enumerate(lines) if re.search(pattern, line))

    assert at(r"^cat > /usr/local/sbin/ada-imds-guard ") < at(r"^systemctl enable --now docker$")
    assert at(r"docker.service.d/10-ada.conf <<") < at(r"^systemctl enable --now docker$")
    assert at(r"^/usr/local/sbin/ada-imds-guard check") > at(r"^systemctl enable --now docker$")
    assert (AWS / "host" / "ada-imds-guard.sh").read_text() in rendered  # the repository's own file
    assert (AWS / "host" / "docker-ada.conf").read_text() in rendered


def test_after_an_unclean_reboot_docker_restarts_containers_only_behind_the_guard(running: Host) -> None:
    running.reboot(clean=False)  # rules and /run/ada are gone; Docker will restart what ran
    assert running.rules() == {}

    outcome = running.boot()

    assert outcome == ["ada-secrets.service=ok", "docker.service=ok", "ada-stack.service=ok"]
    assert running.violations() == []  # every restarted container found the guard and /run/ada
    assert running.containers()["api"] == (OLD, True)


def test_after_a_clean_shutdown_the_stack_starts_in_order(running: Host) -> None:
    stopped = running.run("stack.sh", "stop", release=OLD)  # ada-stack.service's ExecStop
    assert stopped.returncode == 0, stopped.stderr
    running.reboot(clean=True)

    outcome = running.boot()

    assert outcome[-1] == "ada-stack.service=ok" and running.violations() == []
    assert all(up for _, up in running.containers().values())


def test_a_guard_that_cannot_be_applied_keeps_docker_and_the_stack_down(running: Host) -> None:
    running.reboot(clean=False)
    running.env["STUB_IPTABLES_FAIL"] = r"-N ADA-IMDS"

    outcome = running.boot()

    assert "docker.service=failed" in outcome and "ada-stack.service=failed" in outcome
    assert not any(up for _, up in running.containers().values())
    assert running.violations() == []


def test_without_its_secrets_a_committed_release_stays_down_until_they_come(running: Host) -> None:
    running.reboot(clean=False)
    running.env["STUB_PARAMS"] = ""  # Parameter Store cannot be read at boot

    outcome = running.boot()

    assert outcome == ["ada-secrets.service=failed", "docker.service=failed", "ada-stack.service=failed"]
    assert not any(up for _, up in running.containers().values())  # nothing on stale secrets
    assert running.violations() == [] and any(e.startswith("docker_held reason=no_secrets") for e in running.events())

    # ada-secrets.service retries; once it succeeds it starts Docker and the stack itself.
    running.env["STUB_PARAMS"] = str(running.params)
    secrets = unit_fields(AWS / "systemd" / "ada-secrets.service")
    assert secrets["ExecStartPost"] == ["/usr/bin/systemctl --no-block start docker.service ada-stack.service"]
    assert secrets["Restart"] == ["on-failure"]
    fetched = running.run("fetch-secrets.sh", release=OLD)
    assert fetched.returncode == 0 and running.start_docker().returncode == 0
    assert running.run("stack.sh", "up", release=OLD).returncode == 0
    assert all(up for _, up in running.containers().values()) and running.violations() == []


def test_docker_restarting_with_the_secrets_in_place_starts(running: Host) -> None:
    assert running.start_docker().returncode == 0  # systemctl restart docker: both checks pass again


def test_a_host_with_nothing_committed_starts_docker_without_secrets(host: Host) -> None:
    gate = subprocess.run(["sh", str(host.stubs / "ada-secrets-gate")], capture_output=True, text=True, env=host.env)

    assert gate.returncode == 0 and "no release is committed" in gate.stderr
    assert not host.run_dir.exists()  # the first deployment fetches them itself, before any container


def test_the_guard_is_idempotent_and_orders_its_rules(host: Host) -> None:
    guard = ["sh", str(host.stubs / "ada-imds-guard")]
    # Half a guard: the drop rule, but no exception and no jump (as after a manual edit).
    subprocess.run([str(host.stubs / "iptables"), "-t", "raw", "-N", "ADA-IMDS"], env=host.env, check=True)
    subprocess.run([str(host.stubs / "iptables"), "-t", "raw", "-A", "ADA-IMDS", "-j", "DROP"], env=host.env, check=True)
    assert subprocess.run([*guard, "check"], env=host.env, capture_output=True).returncode == 1

    for _ in range(2):
        assert subprocess.run([*guard, "apply"], env=host.env, capture_output=True).returncode == 0

    assert host.rules()["ADA-IMDS"] == ["-s 10.90.2.0/24 -i ada-app -j RETURN", "-j DROP"]
    assert host.rules()["PREROUTING"] == ["-d 169.254.169.254/32 -j ADA-IMDS"]
    assert subprocess.run([*guard, "check"], env=host.env, capture_output=True).returncode == 0


def test_a_rule_that_goes_missing_is_restored_and_recorded(running: Host) -> None:
    subprocess.run([str(running.stubs / "iptables"), "-t", "raw", "-D", "PREROUTING", "-d", "169.254.169.254/32",
                    "-j", "ADA-IMDS"], env=running.env, check=True)  # fmt: skip
    guard = ["sh", str(running.stubs / "ada-imds-guard")]
    assert subprocess.run([*guard, "check"], env=running.env, capture_output=True).returncode == 1

    watched = subprocess.run([*guard, "watch"], env=running.env, capture_output=True)  # the timer

    assert watched.returncode == 0
    assert "imds_guard_restored" in running.events()
    assert subprocess.run([*guard, "check"], env=running.env, capture_output=True).returncode == 0


def test_the_probes_fail_a_release_when_the_metadata_service_leaks_or_is_blocked(running: Host) -> None:
    passed = running.run("imds-probe.sh", "--tag", OLD, release=OLD)
    leaking = running.run("imds-probe.sh", "--tag", OLD, release=OLD, STUB_IMDS="leak")
    blocked = running.run("imds-probe.sh", "--tag", OLD, release=OLD, STUB_IMDS="blocked")

    assert passed.returncode == 0, passed.stderr
    assert leaking.returncode == 1 and "FAILED  a container on ada_edge only: reached the metadata service" in leaking.stderr
    assert blocked.returncode == 1 and "FAILED  api (app network): not answered, expected allowed" in blocked.stderr
    program = running.log.read_text()  # the probe programs the containers were given
    assert 'call("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"})' in program  # IMDSv2
    assert '"/latest/meta-data/iam/info", {"X-aws-ec2-metadata-token": token}' in program
    assert "security-credentials" not in program  # never a credential


def test_a_probe_that_did_not_run_is_broken_never_denied(running: Host) -> None:
    # The denied probes' container never started (no image, no network, a broken program): before,
    # its failure read as "denied", the very answer the guard should give.
    broken = running.run("imds-probe.sh", "--tag", OLD, release=OLD, STUB_IMDS="broken")
    no_network = running.run("imds-probe.sh", "--tag", OLD, release=OLD, STUB_IMDS="no-network")
    api_gone = running.run("imds-probe.sh", "--tag", OLD, release=OLD, STUB_FAIL=r"exec -T api python -c")

    assert broken.returncode == 1 and "BROKEN  a container on ada_edge only: the probe did not run" in broken.stderr
    assert "ok      a container on" not in broken.stderr
    assert no_network.returncode == 1 and "BROKEN  a container on ada_edge only: no such network" in no_network.stderr
    assert api_gone.returncode == 1 and "BROKEN  api (app network): the probe did not run" in api_gone.stderr


def test_a_probe_that_reaches_an_error_answer_has_reached_the_metadata_service() -> None:
    # The program itself, against a fake metadata service that answers 401: reachable, not denied.
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Answers401(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:  # noqa: N802 - the stdlib's name
            self.send_response(401)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Answers401)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    program = (AWS / "bin" / "imds-probe.sh").read_text().split("PROBE='", 1)[1].split("\n'\n", 1)[0]
    program = program.replace("http://169.254.169.254", f"http://127.0.0.1:{server.server_port}")
    try:
        result = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=30)
    finally:
        server.shutdown()

    assert result.returncode == 0
    assert '"ran": true, "reached": true, "answered": false' in result.stdout
