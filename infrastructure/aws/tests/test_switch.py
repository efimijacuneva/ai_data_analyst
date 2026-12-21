"""Switches that fail or are cut off half-way (conftest.py: STUB_FAIL, STUB_PARTIAL_UP,
STUB_KILL_ON). In every case: the API and worker of two releases never run at once (the docker
stub writes a VIOLATION when they would), the committed state names a release that runs, and
an interrupted switch blocks every other switch until it is recovered."""

import json
import os
import subprocess

import pytest

from conftest import NEW, OLD, Host


def _deployed(running: Host) -> Host:
    """OLD bootstrapped, NEW deployed: NEW runs, OLD is the previous release."""
    running.install(NEW)
    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
    assert result.returncode == 0, result.stderr
    return running


def _only(host: Host, tag: str) -> bool:
    return {t for t, up in host.containers().values() if up} == {tag} and all(
        up for _, up in host.containers().values())


def test_the_overlap_detector_sees_two_releases_at_once(running: Host) -> None:
    """The check the other tests rely on: the old way back (start the old release while a part
    of the new one runs) is caught."""
    running.install(NEW)
    env = {**running.env, "STUB_PARTIAL_UP": "up", "STUB_PARTIAL_SERVICE": "worker"}
    compose = ["docker", "compose", "-p", "ada", "-f", str(running.releases / NEW / "compose.production.yml"), "up", "-d"]
    subprocess.run(compose, env=env, capture_output=True)  # NEW's worker came up, then the up failed
    compose[5] = str(running.releases / OLD / "compose.production.yml")
    subprocess.run(compose, env=running.env, capture_output=True)  # the old release started over it

    assert any("two releases at once" in v for v in running.violations())


def test_a_partial_start_goes_back_drained(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW,
                         STUB_PARTIAL_UP=r"^sha-2+\|up -d --wait --remove-orphans")  # NEW's worker only

    assert result.returncode == 1
    assert running.violations() == []  # NEW's worker stopped before OLD's API started
    assert _only(running, OLD) and running.committed() == (OLD, "") and running.journal() == {}
    assert f"rollback_succeeded tag={OLD}" in running.events()


def test_a_partial_start_of_a_rollback_goes_back_to_the_running_release(running: Host) -> None:
    host = _deployed(running)

    result = host.run("deploy.sh", "--mode", "rollback", release=NEW,
                      STUB_PARTIAL_UP=r"^sha-1+\|up -d --wait --remove-orphans")  # fmt: skip

    assert result.returncode == 1
    assert host.violations() == []
    assert _only(host, NEW) and host.committed() == (NEW, OLD)


def test_a_failure_while_stopping_restarts_the_old_release_and_switches_nothing(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_FAIL=r"\|stop api worker")

    assert result.returncode == 1 and "not drained: nothing was switched" in result.stderr
    assert _only(running, OLD) and running.committed() == (OLD, "") and running.journal() == {}
    assert not any(f"{NEW}|up" in call for call in running.calls())


def test_when_the_old_release_cannot_start_again_the_switch_stays_journalled(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW,
                         STUB_FAIL=r"\|stop api worker|^sha-1+\|up -d --wait$")  # fmt: skip

    assert result.returncode == 1 and "run --mode recover" in result.stderr
    assert running.journal()["step"] == "restart_failed"
    blocked = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
    assert blocked.returncode == 1 and "run --mode recover first" in blocked.stderr

    recovered = running.run("deploy.sh", "--mode", "recover", release=OLD)

    assert recovered.returncode == 0, recovered.stderr
    assert _only(running, OLD) and running.journal() == {} and running.violations() == []


@pytest.mark.parametrize("cut", [
    r"\|stop api worker",  # while draining
    r"wait-drained",
    r"^sha-2+\|up -d --wait postgres redis",  # while starting the new release
    r"^sha-2+\|run --rm migrate",
    r"^sha-2+\|up -d --wait --remove-orphans",
    r"^sha-2+\|exec -T api python -c",  # while verifying it (the IMDS probe)
    r"systemctl\|enable",  # while installing its host units
])  # fmt: skip
def test_an_interrupted_switch_is_recovered_to_the_committed_release(running: Host, cut: str) -> None:
    running.install(NEW)

    killed = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_KILL_ON=cut)

    assert killed.returncode != 0
    assert running.journal()["to"] == NEW and running.committed() == (OLD, "")
    blocked = running.run("deploy.sh", "--mode", "rollback", release=OLD)
    assert blocked.returncode == 1 and "run --mode recover first" in blocked.stderr

    recovered = running.run("deploy.sh", "--mode", "recover", release=OLD)

    assert recovered.returncode == 0, recovered.stderr
    assert _only(running, OLD) and running.committed() == (OLD, "") and running.journal() == {}
    assert running.current_link() == str(running.releases / OLD)
    assert running.violations() == []


def test_a_switch_cut_off_after_its_commit_is_recovered_to_the_new_release(running: Host) -> None:
    running.install(NEW)
    # The new release passed verify.sh, its units were installed and the state committed; the
    # power went before /opt/ada/current was switched and the journal cleared.
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
    (running.state / "switch").write_text(f"mode=deploy\nfrom={OLD}\nto={NEW}\nstep=committing\n")
    os.remove(running.opt / "current")
    os.symlink(running.releases / OLD, running.opt / "current")

    recovered = running.run("deploy.sh", "--mode", "recover", release=OLD)

    assert recovered.returncode == 0, recovered.stderr
    assert _only(running, NEW) and running.current_link() == str(running.releases / NEW)
    assert running.committed() == (NEW, OLD) and running.journal() == {}


def test_an_interrupted_switch_and_an_unclean_reboot_come_back_drained(running: Host) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_KILL_ON=r"^sha-2+\|run --rm migrate")
    running.reboot(clean=False)  # Docker restarts what ran: NEW's database half, OLD's frontend

    outcome = running.boot()

    assert outcome == ["ada-secrets.service=ok", "docker.service=ok", "ada-stack.service=ok"], outcome
    assert running.violations() == []
    assert _only(running, OLD) and running.journal() == {} and running.committed() == (OLD, "")


def test_recover_without_an_interrupted_switch_changes_nothing(running: Host) -> None:
    before = len(running.compose_calls())

    result = running.run("deploy.sh", "--mode", "recover", release=OLD)

    assert result.returncode == 0 and "no interrupted switch" in result.stderr
    assert not any("|up" in c or "|stop" in c for c in running.compose_calls()[before:])


def test_the_state_is_committed_only_after_the_host_units_are_installed(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW,
                         STUB_SYSTEMCTL_FAIL=r"^enable")  # fmt: skip

    assert result.returncode == 1
    assert running.committed() == (OLD, "") and _only(running, OLD)
    assert f"deploy_failed tag={NEW} mode=deploy step=host_configuration" in running.events()
    systemd = json.loads((running.stub_state / "systemd.json").read_text())
    assert systemd  # the old release's units were installed again on the way back
