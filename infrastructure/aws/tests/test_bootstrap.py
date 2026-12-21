"""The first deployment on a host that starts empty (conftest.py): only the user data's marker,
the IMDS guard Docker applies when it starts, and nothing a release would install. Nothing is
created beforehand to make a test pass: no /run/ada, no firewall rule, no unit, no state."""

import json
import re

import pytest

from conftest import NEW, OLD, REPO, Host, digests


def _first_index(calls: list[str], needle: str) -> int:
    return next(i for i, call in enumerate(calls) if needle in call)


def test_an_empty_host_has_nothing_but_the_user_datas_marker(host: Host) -> None:
    assert not host.run_dir.exists() and not host.state.exists() and host.rules() == {}
    assert list(host.systemd.iterdir()) == [] and not (host.opt / "current").exists()


def test_the_first_deployment_on_an_empty_host_establishes_everything_in_order(host: Host) -> None:
    assert host.start_docker().returncode == 0  # Docker's unit applies the guard first
    assert host.install(NEW).returncode == 0
    start = len(host.calls())

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert result.returncode == 0, result.stderr
    calls = host.calls()[start:]
    guard = _first_index(calls, "iptables|-t raw -C ADA-IMDS")
    secrets = _first_index(calls, "aws|ssm get-parameters-by-path")
    first_up = _first_index(calls, "|up -d --wait postgres redis")
    assert guard < secrets < first_up  # guard checked and secrets fetched before any container
    assert _first_index(calls, "|run --rm prepare-backups") < first_up
    assert _first_index(calls, "|run --rm migrate") < _first_index(calls, "|up -d --wait --remove-orphans")
    assert _first_index(calls, "|exec -T api python -c") > first_up  # the IMDS probes ran (verify.sh)
    assert host.violations() == []  # no container without the guard or without /run/ada
    assert (host.run_dir / "config.env").exists() and (host.run_dir / "redis.conf").exists()
    assert host.committed() == (NEW, "") and host.journal() == {}
    assert host.current_link() == str(host.releases / NEW)
    assert {"ada-secrets.service", "ada-stack.service"} <= set(json.loads((host.stub_state / "systemd.json").read_text())["enabled"])
    assert f"bootstrap_succeeded tag={NEW}" in host.events()
    assert {name: tag for name, (tag, up) in host.containers().items() if up} == dict.fromkeys(
        ["postgres", "redis", "mlflow", "api", "worker", "frontend"], NEW)


def test_units_are_installed_and_the_state_committed_only_after_verification(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    calls = host.calls()
    last_probe = max(i for i, call in enumerate(calls) if "--network ada_edge" in call or "exec -T worker python -c" in call)
    assert _first_index(calls, "systemctl|enable") > last_probe


def test_without_the_imds_guard_nothing_starts(host: Host) -> None:
    host.install(NEW)  # Docker was never started through its unit: no rule exists

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert result.returncode == 1 and "imds_guard" in result.stderr
    assert not any("|up " in call for call in host.compose_calls())
    assert host.committed() == ("", "") and host.journal() == {}
    assert f"bootstrap_failed tag={NEW} step=imds_guard" in host.events()


def test_without_its_secrets_nothing_starts(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_PARAMS="")  # init-secrets.sh not run

    assert result.returncode == 1 and "step=secrets" in " ".join(host.events())
    assert not any("|up " in call for call in host.compose_calls())
    assert not (host.run_dir / "app.env").exists()


def test_a_failed_first_deployment_stops_what_it_started_and_runs_again(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    failed = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_FAIL=r"run --rm migrate")

    assert failed.returncode == 1 and "nothing was committed" in failed.stderr
    assert not any(up for _, up in host.containers().values())  # stopped, volumes kept
    assert not any("down" in call or "volume rm" in call for call in host.calls())
    assert host.committed() == ("", "") and host.journal() == {}

    again = host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert again.returncode == 0, again.stderr
    assert host.committed() == (NEW, "")
    assert host.violations() == []


def test_a_half_initialised_database_is_refused_and_never_dropped(host: Host) -> None:
    # Roles and databases may exist after an interrupted first start: the init script's own
    # completion marker is the evidence, and it never came.
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_DB_MARKER="", ADA_DB_INIT_WAIT_SECONDS="2")

    assert result.returncode == 1 and "no completion marker" in result.stderr
    assert "remove the volume ada_postgres-data by hand" in result.stderr
    assert not any("migrate" in call for call in host.compose_calls())
    assert not any("down" in call or "volume" in call for call in host.calls())
    assert host.committed() == ("", "") and host.journal() == {}  # stopped, then reconciled


CHECK_SETUP = (REPO / "infrastructure" / "docker" / "postgres" / "check-setup.sql").read_text()


@pytest.mark.parametrize("problems", [
    "the three roles are not as created", "a role is a member of another role", "CONNECT is not as set up",
    "production.conf is not in effect", "passwords are not scram-sha-256", "durability or data checksums are off",
    "the application schema is not as set up", "the application''s default privileges are not as set up",
    "the MLflow schema is not as set up", "the databases have other owners|the application schema is not as set up",
])  # fmt: skip
def test_a_database_set_up_otherwise_than_production_is_refused(host: Host, problems: str) -> None:
    # The stub answers with check-setup.sql's own messages; verify_database_setup.py breaks each
    # of these on a real cluster and sees the file report it.
    assert all(f"'{p}'" in CHECK_SETUP for p in problems.split("|"))
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_DB_PROBLEMS=problems.replace("''", "'"))

    assert result.returncode == 1 and "is not set up as production's" in result.stderr
    assert all(p.replace("''", "'") in result.stderr for p in problems.split("|"))
    assert not any("migrate" in call for call in host.compose_calls()) and host.committed() == ("", "")
    assert host.journal() == {} and not any(up for _, up in host.containers().values())  # stopped, reconciled


def test_a_setup_check_that_cannot_run_is_refused(host: Host) -> None:
    # A database or schema missing stops psql (ON_ERROR_STOP): never read as "nothing differs".
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW,
                      STUB_DB_CHECK_ERROR='psql:/scripts/check-setup.sql:35: ERROR:  database "mlflow" does not exist')  # fmt: skip

    assert result.returncode == 1 and 'database "mlflow" does not exist' in result.stderr
    assert "the setup could not be checked" in result.stderr
    assert not any("migrate" in call for call in host.compose_calls()) and host.committed() == ("", "")


def test_the_setup_check_is_in_the_bundle_where_postgres_reads_it() -> None:
    dockerfile = (REPO / "infrastructure" / "aws" / "host-bundle.Dockerfile").read_text()
    compose = (REPO / "infrastructure" / "aws" / "compose.production.yml").read_text()
    bootstrap = (REPO / "infrastructure" / "aws" / "bin" / "bootstrap.sh").read_text()
    init = (REPO / "infrastructure" / "docker" / "postgres" / "production" / "01-roles-and-databases.sh").read_text()

    assert "infrastructure/docker/postgres/check-setup.sql /bundle/postgres/" in dockerfile
    assert "- ./postgres:/scripts:ro" in compose and "-f /scripts/check-setup.sql" in bootstrap
    marker = bootstrap.split('INIT_MARKER="', 1)[1].split('"', 1)[0]
    assert f"COMMENT ON DATABASE :\"app_db\" IS '{marker}';" in init  # the init script's last step


# --- the official image's init server: on its socket only, with the marker, then it stops --------


def _postgres_calls(host: Host) -> list[str]:
    return [c for c in host.compose_calls() if "exec -T postgres " in c or "run --rm migrate" in c]


def test_the_first_deployment_waits_for_the_final_server_not_the_init_server(host: Host) -> None:
    # The image runs the init scripts on a temporary server that answers on its socket only: the
    # marker is already there, production.conf is not read yet. It then stops (refusing
    # connections) before the final server starts on TCP. Nothing may be checked or migrated
    # before that final server.
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_PG_PHASES="init:3,shutdown:2")

    assert result.returncode == 0, result.stderr
    assert host.violations() == [] and host.committed() == (NEW, "")


def test_a_final_server_that_starts_late_is_waited_for(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_PG_PHASES="init:2,shutdown:9")

    assert result.returncode == 0, result.stderr
    assert host.violations() == []
    calls = _postgres_calls(host)
    waited = _first_index(calls, "wait-final-server.sh")
    assert waited < _first_index(calls, "shobj_description") < _first_index(calls, "check-setup.sql")
    assert waited < _first_index(calls, "migrate")


def test_the_final_server_is_waited_for_over_tcp_within_a_bound(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    host.run("bootstrap.sh", "--tag", NEW, release=NEW, ADA_DB_INIT_WAIT_SECONDS="7")

    assert any(c.endswith("exec -T postgres sh /scripts/wait-final-server.sh 7") for c in host.compose_calls())
    script = (REPO / "infrastructure" / "docker" / "postgres" / "wait-final-server.sh").read_text()
    assert 'pg_isready -q -h 127.0.0.1 -p 5432' in script  # the init server never listens on TCP


def test_a_final_server_that_never_comes_is_refused_and_nothing_is_dropped(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_PG_PHASES="init:1000", STUB_PG_FINAL="never",
                      ADA_DB_INIT_WAIT_SECONDS="5")  # fmt: skip

    assert result.returncode == 1
    assert "the final PostgreSQL server was not up within 5 s (last seen: only the image's init server" in result.stderr
    assert not any("migrate" in call for call in host.compose_calls())
    assert not any("down" in call or "volume" in call for call in host.calls())
    assert host.committed() == ("", "") and host.journal() == {}  # stopped, then reconciled
    assert not any(up for _, up in host.containers().values()) and host.violations() == []


# --- an unresolved first deployment: never overwritten, never left running ------------------------

OTHER = "sha-" + "3" * 40


def _interrupted(host: Host) -> Host:
    host.start_docker()
    host.install(NEW)
    host.install(OTHER)
    killed = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_KILL_ON=r"run --rm migrate")
    assert killed.returncode != 0 and host.journal()["to"] == NEW
    assert any(up for _, up in host.containers().values())  # it left containers running
    return host


def test_an_interrupted_first_deployment_resumes_with_the_same_release(host: Host) -> None:
    _interrupted(host)

    resumed = host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert resumed.returncode == 0, resumed.stderr
    assert "resuming the unresolved first deployment" in resumed.stderr
    assert host.committed() == (NEW, "") and host.journal() == {} and host.violations() == []


def test_another_first_release_is_refused_and_the_journal_kept(host: Host) -> None:
    _interrupted(host)
    journal = host.journal()
    before = len(host.calls())

    refused = host.run("bootstrap.sh", "--tag", OTHER, release=OTHER)

    assert refused.returncode == 1 and f"an unresolved first deployment of {NEW}" in refused.stderr
    assert host.journal() == journal  # never overwritten with the other target
    assert not any(OTHER in call or "|up" in call or "|stop" in call for call in host.calls()[before:])


def test_recover_stops_what_it_left_then_another_release_may_start(host: Host) -> None:
    _interrupted(host)

    recovered = host.run("deploy.sh", "--mode", "recover", release=NEW)

    assert recovered.returncode == 0, recovered.stderr
    assert not any(up for _, up in host.containers().values()) and host.journal() == {}
    assert "recover_succeeded committed=none" in host.events()
    again = host.run("deploy.sh", "--mode", "recover", release=NEW)  # idempotent
    assert again.returncode == 0 and host.journal() == {}
    first = host.run("bootstrap.sh", "--tag", OTHER, release=OTHER)
    assert first.returncode == 0, first.stderr
    assert host.committed() == (OTHER, "") and host.violations() == []


def test_a_stop_that_fails_keeps_the_journal_and_blocks_every_deployment(host: Host) -> None:
    _interrupted(host)

    failed = host.run("deploy.sh", "--mode", "recover", release=NEW, STUB_FAIL=r"^docker\|stop")

    assert failed.returncode == 1 and "the journal is kept" in failed.stderr
    assert host.journal()["to"] == NEW and host.journal()["step"] == "reconcile_failed"
    assert host.run("bootstrap.sh", "--tag", OTHER, release=OTHER).returncode == 1
    assert host.run("deploy.sh", "--mode", "deploy", "--tag", OTHER, release=OTHER).returncode == 1


def test_a_stop_that_leaves_a_container_running_is_a_failed_stop(host: Host) -> None:
    _interrupted(host)

    failed = host.run("deploy.sh", "--mode", "recover", release=NEW, STUB_STOP_LEAVES="postgres")

    assert failed.returncode == 1 and host.journal()["step"] == "reconcile_failed"
    assert host.containers()["postgres"][1] is True


def test_a_failed_first_deployment_whose_cleanup_fails_keeps_its_journal(host: Host) -> None:
    host.start_docker()
    host.install(NEW)
    host.install(OTHER)

    failed = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_FAIL=r"run --rm migrate|^docker\|stop")

    assert failed.returncode == 1 and "the journal is kept" in failed.stderr
    assert host.journal()["to"] == NEW and host.journal()["step"] == "cleanup_failed_start"
    assert "bootstrap_cleanup_failed" in " ".join(host.events())
    assert host.run("bootstrap.sh", "--tag", OTHER, release=OTHER).returncode == 1  # blocked
    assert host.run("deploy.sh", "--mode", "recover", release=NEW).returncode == 0  # the stop works now
    assert host.run("bootstrap.sh", "--tag", OTHER, release=OTHER).returncode == 0


def test_recover_on_a_host_nothing_was_deployed_to_changes_nothing(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    result = host.run("deploy.sh", "--mode", "recover", release=NEW)

    assert result.returncode == 0 and "nothing is committed and nothing runs" in result.stderr
    assert host.events() == [] and host.journal() == {}


def test_bootstrapping_the_committed_healthy_release_again_changes_nothing(running: Host) -> None:
    before = len(running.calls())

    result = running.run("bootstrap.sh", "--tag", OLD, release=OLD)

    assert result.returncode == 0 and "nothing to do" in result.stderr
    assert not any("|up " in call or "|stop" in call for call in running.calls()[before:])


def test_a_host_with_a_committed_release_is_not_bootstrapped_again(running: Host) -> None:
    running.install(NEW)

    result = running.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert result.returncode == 1 and "switches are deploy.sh's" in result.stderr
    assert running.committed() == (OLD, "")


def test_an_interrupted_first_deployment_blocks_switches_until_recovered(host: Host) -> None:
    host.start_docker()
    host.install(NEW)

    killed = host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_KILL_ON=r"run --rm migrate")

    assert killed.returncode != 0
    assert host.journal()["mode"] == "initial" and host.journal()["step"] == "starting"
    assert host.committed() == ("", "")
    refused = host.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
    assert refused.returncode == 1 and "an interrupted switch (initial" in refused.stderr
    resumed = host.run("bootstrap.sh", "--tag", NEW, release=NEW)  # running it again is the way on
    assert resumed.returncode == 0, resumed.stderr
    assert host.committed() == (NEW, "") and host.journal() == {}


# --- the bundle: what the compose file and the units run must be in it ---------------------------


def test_the_bundle_holds_every_script_the_stack_and_its_units_run(host: Host) -> None:
    bundle = host.root / "bundle"  # built from host-bundle.Dockerfile's COPY lines
    compose = (bundle / "compose.production.yml").read_text()
    for script in re.findall(r"/scripts/([\w.-]+\.sh)", compose):
        assert (bundle / "postgres" / script).exists(), f"compose runs /scripts/{script}: not in the bundle"
    for script in re.findall(r"/opt/ada/bin/([\w.-]+)", compose):
        assert (bundle / "bin" / script).exists(), script
    for unit in (bundle / "systemd").glob("*.service"):
        for script in re.findall(r"/opt/ada/current/bin/([\w.-]+)", unit.read_text()):
            assert (bundle / "bin" / script).exists(), f"{unit.name} runs {script}: not in the bundle"


# --- ada-install-bundle: a release is its image digests ----------------------------------------


def test_a_release_records_its_four_image_digests(host: Host) -> None:
    result = host.install(NEW)

    assert result.returncode == 0, result.stderr
    release_env = (host.releases / NEW / "release.env").read_text()
    host_digest, backend, frontend, mlflow = digests("2").split(",")
    assert f"ADA_BACKEND_IMAGE=123456789012.dkr.ecr.eu-central-1.amazonaws.com/ai-data-analyst-backend:{NEW}@{backend}" in release_env
    assert "ADA_FRONTEND_IMAGE=" in release_env and frontend in release_env and mlflow in release_env
    assert any(f"docker|pull --quiet 123456789012.dkr.ecr.eu-central-1.amazonaws.com/ai-data-analyst-host@{host_digest}"
               in call for call in host.calls())  # the bundle by digest, not by tag


def test_installing_a_release_again_with_the_same_digests_changes_nothing(host: Host) -> None:
    host.install(NEW)
    pulls = sum("docker|pull" in call for call in host.calls())

    again = host.install(NEW)

    assert again.returncode == 0 and "installed already" in again.stdout
    assert sum("docker|pull" in call for call in host.calls()) == pulls


def test_a_tag_never_changes_meaning(host: Host) -> None:
    host.install(NEW)

    other = host.install(NEW, seed="a")

    assert other.returncode == 1 and "other image digests: refused" in other.stderr


def test_a_release_without_pinned_images_does_not_run(host: Host) -> None:
    host.start_docker()
    host.install(NEW)
    release_env = host.releases / NEW / "release.env"
    release_env.write_text(release_env.read_text().replace("@sha256:", ":latest-", 1))

    result = host.run("bootstrap.sh", "--tag", NEW, release=NEW)

    assert result.returncode == 1 and "not pinned to a digest" in result.stderr
    assert host.compose_calls() == []
