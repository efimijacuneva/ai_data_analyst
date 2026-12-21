"""The host scripts on the fake host (conftest.py): the order of a switch, refusals, rollback,
idempotence, dry runs, backups, secrets and the host units."""

import fcntl
import json
import stat
import subprocess
from typing import Any

import pytest

from conftest import NEW, OLD, PARAMS, Host, digests


def _actions(host: Host, since: int = 0) -> list[str]:
    """The compose calls that change something, as "<tag>|<action>"."""
    actions = []
    for line in host.compose_calls()[since:]:
        tag, rest = line.split("|", 1)
        words = [w for w in rest.split() if w not in ("--profile", "tools", "--quiet", "-T")]
        if words[:2] == ["run", "--rm"]:
            words = [w for w in words if w not in ("--no-deps", "python", "-m", "app.core.admission_status")]
            words = words[:4] if words[2] == "api" else words[:3]
            if words[-1] == "status":
                continue  # reads the admission state only
        elif words[:1] in (["up"], ["stop"], ["pull"]):
            words = [w for w in words if not w.startswith("--") and w != "-d"]
        else:
            continue  # ps and exec: the checks
        actions.append(f"{tag[:5]}|{' '.join(words)}")
    return actions


# --- every script refuses to act anywhere but an ADA host ------------------------------------


def test_nothing_runs_without_the_instance_marker(host: Host) -> None:
    host.instance_env.unlink()  # a laptop, the development stack, a CI runner

    for script, args in (("deploy.sh", ["--mode", "deploy", "--tag", NEW]), ("bootstrap.sh", ["--tag", NEW]),
                         ("fetch-secrets.sh", []), ("ada-backup.sh", []), ("install-host.sh", []),
                         ("stack.sh", ["up"]), ("verify.sh", ["--tag", NEW]),
                         ("imds-probe.sh", ["--tag", NEW])):  # fmt: skip
        result = host.run(script, *args)
        assert result.returncode == 1, script
        assert "not an ADA host, nothing was done" in result.stderr, script
    assert host.install(NEW).returncode == 1
    assert host.calls() == []


# --- deploy.sh ----------------------------------------------------------------------------------


def test_a_tag_must_be_a_full_commit_hash(running: Host) -> None:
    before = len(running.calls())

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", "latest", release=OLD)

    assert result.returncode == 1 and "sha-<40 hex digits>" in result.stderr
    assert running.calls()[before:] == []


def test_the_first_release_is_not_deploy_shs(host: Host) -> None:
    result = host.run("deploy.sh", "--mode", "initial", "--tag", NEW)

    assert result.returncode == 1 and "bootstrap.sh" in result.stderr
    assert host.calls() == []


def test_a_switch_backs_up_then_drains_the_old_release_before_the_new_one_starts(running: Host) -> None:
    running.install(NEW)
    since = len(running.compose_calls())

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)

    assert result.returncode == 0, result.stderr
    assert _actions(running, since) == [
        f"{NEW[:5]}|pull",
        f"{OLD[:5]}|run --rm prepare-backups",  # the backup's folder, then the drills and the upload
        f"{OLD[:5]}|run --rm verify", f"{OLD[:5]}|run --rm verify", f"{OLD[:5]}|run --rm backup",
        f"{OLD[:5]}|stop api worker",  # every API and worker process stops first ...
        f"{OLD[:5]}|run --rm api wait-drained",  # ... and no lease is left
        f"{NEW[:5]}|up postgres redis",
        f"{NEW[:5]}|run --rm api open",  # admissions opened before anyone asks
        f"{NEW[:5]}|run --rm migrate",
        f"{NEW[:5]}|up",
        f"{NEW[:5]}|run --rm api open",
    ]  # fmt: skip
    assert running.committed() == (NEW, OLD) and running.journal() == {}
    assert running.current_link() == str(running.releases / NEW)
    assert running.violations() == []


def test_no_switch_without_a_backup_that_succeeded_just_before(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_FAIL=r"run --rm backup")

    assert result.returncode == 1 and "nothing was changed" in result.stderr
    assert not any("stop api worker" in call for call in running.calls())
    assert running.committed() == (OLD, "") and running.journal() == {}
    assert "backup_failed step=upload" in running.events()


def test_leases_still_held_mean_the_old_release_starts_again_and_nothing_switches(running: Host) -> None:
    running.install(NEW)
    since = len(running.compose_calls())

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_FAIL=r"wait-drained")

    assert result.returncode == 1 and "not drained: nothing was switched" in result.stderr
    assert _actions(running, since)[-2:] == [f"{OLD[:5]}|up", f"{OLD[:5]}|run --rm api open"]
    assert not any("migrate" in call for call in running.compose_calls()[since:])
    assert running.committed() == (OLD, "") and running.journal() == {}
    assert {tag for tag, up in running.containers().values() if up} == {OLD}


def test_a_failed_migration_goes_back_drained_to_the_running_release(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_FAIL=r"run --rm migrate")

    assert result.returncode == 1
    assert running.committed() == (OLD, "") and running.journal() == {}
    assert running.events()[-2:] == [f"deploy_failed tag={NEW} mode=deploy step=start", f"rollback_succeeded tag={OLD}"]
    assert {tag for tag, up in running.containers().values() if up} == {OLD}
    assert running.violations() == []


def test_a_release_that_fails_verification_is_rolled_back(running: Host) -> None:
    running.install(NEW)

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW,
                         STUB_BAD_RELEASE=NEW, ADA_VERIFY_WAIT_SECONDS="2")  # fmt: skip

    assert result.returncode == 1
    assert running.committed() == (OLD, "")
    assert f"rollback_succeeded tag={OLD}" in running.events()
    assert running.containers()["api"] == (OLD, True)


def test_deploying_the_running_healthy_release_again_changes_nothing(running: Host) -> None:
    since = len(running.compose_calls())

    result = running.run("deploy.sh", "--mode", "deploy", "--tag", OLD, release=OLD)

    assert result.returncode == 0 and "nothing to do" in result.stderr
    assert _actions(running, since) == []
    assert running.committed() == (OLD, "")


def test_rollback_runs_the_previous_release_from_the_host_alone(running: Host) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
    since = len(running.calls())

    result = running.run("deploy.sh", "--mode", "rollback", release=NEW)

    assert result.returncode == 0, result.stderr
    assert running.committed() == (OLD, NEW)
    later = running.calls()[since:]
    assert not any("migrate" in call for call in later)  # the schema stays as it is
    assert any(f"{OLD}|pull --quiet --policy missing" in call for call in later)  # local images first
    assert not any(call.startswith(("aws|", "docker|login", "docker|pull")) for call in later)  # no registry, no GitHub
    assert running.containers()["worker"] == (OLD, True) and running.violations() == []


def test_a_rollback_goes_on_when_its_backup_fails(running: Host) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)

    result = running.run("deploy.sh", "--mode", "rollback", release=NEW, STUB_FAIL=r"run --rm backup")

    assert result.returncode == 0, result.stderr
    assert f"backup_failed_before_rollback tag={NEW}" in running.events()
    assert running.committed() == (OLD, NEW)


READ_ONLY = (r"^sha-[0-9a-f]+\|ps( |$)", r"^docker\|ps ", r"^docker\|inspect ", r"^docker\|network inspect ",
             r"^iptables\|-t raw -[CS] ")  # fmt: skip


def _changes(host: Host, since: int) -> list[str]:
    """Every call since ``since`` that is not a read: what a dry run must never make."""
    import re

    return [c for c in host.calls()[since:] if not any(re.search(p, c) for p in READ_ONLY)]


def _snapshot(host: Host) -> tuple[Any, ...]:
    return (host.committed(), host.journal(), host.events(), host.current_link(), host.containers(),
            sorted(p.name for p in host.systemd.iterdir()), host.rules())  # fmt: skip


@pytest.mark.parametrize("args", [("--mode", "deploy", "--tag", NEW), ("--mode", "rollback"), ("--mode", "recover")])
def test_a_dry_run_of_deploy_sh_only_reads(running: Host, args: tuple[str, ...]) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)  # NEW runs, OLD is the previous
    before, since = _snapshot(running), len(running.calls())

    result = running.run("deploy.sh", *args, "--dry-run", release=NEW)

    assert result.returncode == 0, result.stderr
    assert "(dry run)" in result.stderr
    assert _changes(running, since) == []  # no pull, backup, stop, start, migration, probe container
    assert _snapshot(running) == before


def test_a_dry_run_of_the_first_deployment_only_reads(host: Host) -> None:
    host.start_docker()
    host.install(NEW)
    before, since = _snapshot(host), len(host.calls())

    result = host.run("bootstrap.sh", "--tag", NEW, "--dry-run", release=NEW)

    assert result.returncode == 0, result.stderr
    assert _changes(host, since) == [] and _snapshot(host) == before
    assert not host.run_dir.exists()  # not even the secrets were fetched


def test_a_dry_run_recovery_of_an_unresolved_first_deployment_stops_nothing(host: Host) -> None:
    host.start_docker()
    host.install(NEW)
    host.run("bootstrap.sh", "--tag", NEW, release=NEW, STUB_KILL_ON=r"run --rm migrate")
    before, since = _snapshot(host), len(host.calls())

    recover = host.run("deploy.sh", "--mode", "recover", "--dry-run", release=NEW)
    boot_recover = host.run("stack.sh", "up", "--dry-run", release=NEW)  # at boot, it recovers first

    assert recover.returncode == 0 and boot_recover.returncode == 0, recover.stderr + boot_recover.stderr
    assert _changes(host, since) == [] and _snapshot(host) == before
    assert host.journal()["to"] == NEW  # still unresolved


def test_a_dry_run_of_the_bundle_installation_downloads_nothing(host: Host) -> None:
    result = subprocess.run(["sh", str(host.stubs / "ada-install-bundle"), NEW, digests("2"), "--dry-run"],
                            capture_output=True, text=True, env=host.env)  # fmt: skip

    assert result.returncode == 0 and "(dry run) would pull" in result.stdout
    assert host.calls() == [] and not (host.releases / NEW).exists()


def test_the_lock_is_taken_before_anything_is_read_or_changed(running: Host) -> None:
    running.install(NEW)
    since = len(running.calls())
    (running.root / "lock").mkdir(exist_ok=True)
    with open(running.root / "lock" / "ada-deploy.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # another deployment holds it

        result = running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW)
        rollback = running.run("deploy.sh", "--mode", "rollback", release=NEW)

    assert result.returncode == 1 and "another deployment is running" in result.stderr
    assert rollback.returncode == 1
    assert running.calls()[since:] == []  # not a single command


def test_status_shows_an_interrupted_switch_and_changes_nothing(running: Host) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_KILL_ON=r"run --rm migrate")
    since = len(running.compose_calls())

    status = running.run("deploy.sh", "--mode", "status", release=OLD)

    assert status.returncode == 0
    assert f"INTERRUPTED SWITCH: deploy from {OLD} to {NEW}, at starting" in status.stdout
    assert _actions(running, since) == []


# --- ada-backup.sh -------------------------------------------------------------------------------


def test_a_backup_runs_as_postgres_and_is_verified_before_it_is_uploaded(running: Host) -> None:
    result = running.run("ada-backup.sh", release=OLD, STUB_FAIL=r"run --rm verify /backups/mlflow")

    assert result.returncode == 1
    assert any("exec -T -u postgres postgres sh /scripts/backup.sh /backups" in call for call in running.calls())
    assert not any("run --rm backup" in call for call in running.calls())
    assert running.events()[-1] == "backup_failed step=verify mlflow-20261022T030000Z-0a1b2c"
    assert (running.state / "last_backup_ok").exists() is False


def test_a_backup_succeeds_only_once_uploaded(running: Host) -> None:
    result = running.run("ada-backup.sh", release=OLD)

    assert result.returncode == 0, result.stderr
    upload = next(call for call in running.calls() if "run --rm backup" in call)
    assert "--bucket ada-acceptance-backups-123" in upload
    assert "/backups/ada-20261022T030000Z-0a1b2c /backups/mlflow-20261022T030000Z-0a1b2c" in upload
    assert running.events()[-1].startswith("backup_succeeded")
    assert (running.state / "last_backup_ok").read_text()


def test_a_timer_backup_waits_for_no_switch(running: Host) -> None:
    running.install(NEW)
    running.run("deploy.sh", "--mode", "deploy", "--tag", NEW, release=NEW, STUB_KILL_ON=r"run --rm migrate")

    result = running.run("ada-backup.sh", release=OLD)

    assert result.returncode == 1 and "an interrupted switch" in result.stderr


def test_the_backup_policy_check_runs_with_the_committed_release(running: Host) -> None:
    result = running.run("backup-policy-check.sh", release=OLD)

    assert result.returncode == 0, result.stderr
    assert any(call.startswith(f"{OLD}|run --rm --entrypoint python backup /opt/ada/bin/backup_policy_check.py "
                               "--bucket ada-acceptance-backups-123") for call in running.calls())  # fmt: skip


# --- fetch-secrets.sh ----------------------------------------------------------------------------


def test_secrets_reach_tmpfs_files_and_never_the_output(host: Host) -> None:
    result = host.run("fetch-secrets.sh")

    assert result.returncode == 0, result.stderr
    app = (host.run_dir / "app.env").read_text()
    assert f"ada_app:{'c' * 48}@postgres:5432/ada" in app and f"JWT_SECRET={'e' * 64}" in app
    assert (host.run_dir / "migrate.env").read_text().count("ada_migrator:" + "b" * 48) == 1
    assert "ADA_BACKUP_BUCKET=ada-acceptance-backups-123" in (host.run_dir / "config.env").read_text()
    assert (host.run_dir / "redis.conf").read_text() == f"requirepass {'f' * 48}\n"
    for name in ("app.env", "migrate.env", "postgres.env", "mlflow.env"):
        assert stat.S_IMODE((host.run_dir / name).stat().st_mode) == 0o400, name
    assert stat.S_IMODE((host.run_dir / "redis.conf").stat().st_mode) == 0o440
    # The redis image's server runs as uid 999, gid 1000: readable through that group only.
    assert (host.run_dir / "redis.conf").stat().st_gid == 1000
    for secret in PARAMS.values():
        if secret.startswith(("a" * 8, "b" * 8, "c" * 8, "d" * 8, "e" * 8, "f" * 8)):
            assert secret not in result.stdout + result.stderr
    assert any("--with-decryption" in call and "/ada/acceptance/" in call for call in host.calls())


def test_a_missing_or_malformed_secret_writes_nothing(host: Host) -> None:
    broken = {**PARAMS, "secret/jwt_secret": "short"}
    del broken["secret/redis_password"]
    host.params.write_text("".join(f"/ada/acceptance/{k}\t{v}\n" for k, v in broken.items()))

    result = host.run("fetch-secrets.sh")

    assert result.returncode == 1
    assert "secret/jwt_secret" in result.stderr and "secret/redis_password" in result.stderr
    assert "short" not in result.stderr
    assert not (host.run_dir / "app.env").exists()


# The language model, from Parameter Store (scripts/aws/set-llm.sh): all of it, or none of it.
GROQ = {"config/llm_provider": "openai_compatible", "config/llm_model": "openai/gpt-oss-120b",
        "config/llm_base_url": "https://api.groq.com/openai/v1", "secret/llm_api_key": "gsk_" + "k" * 52}  # fmt: skip


def _params(host: Host, values: dict[str, str]) -> None:
    host.params.write_text("".join(f"/ada/acceptance/{k}\t{v}\n" for k, v in values.items()))


def test_without_model_parameters_the_settings_file_decides(host: Host) -> None:
    result = host.run("fetch-secrets.sh")

    assert result.returncode == 0, result.stderr
    assert "LLM_" not in (host.run_dir / "config.env").read_text()
    llm = (host.run_dir / "llm.env").read_text()
    assert llm.startswith("#") and "LLM_API_KEY" not in llm  # not empty: the secrets gate needs every file
    assert stat.S_IMODE((host.run_dir / "llm.env").stat().st_mode) == 0o400


def test_the_model_settings_reach_config_and_the_key_only_llm_env(host: Host) -> None:
    _params(host, {**PARAMS, **GROQ})

    result = host.run("fetch-secrets.sh")

    assert result.returncode == 0, result.stderr
    config = (host.run_dir / "config.env").read_text()
    assert "LLM_PROVIDER=openai_compatible\nLLM_MODEL=openai/gpt-oss-120b\n" in config
    assert "LLM_BASE_URL=https://api.groq.com/openai/v1\n" in config
    key = GROQ["secret/llm_api_key"]
    assert (host.run_dir / "llm.env").read_text() == f"LLM_API_KEY={key}\n"
    assert stat.S_IMODE((host.run_dir / "llm.env").stat().st_mode) == 0o400
    for name in ("config.env", "app.env", "migrate.env", "postgres.env", "mlflow.env", "redis.conf"):
        assert key not in (host.run_dir / name).read_text(), name
    assert key not in result.stdout + result.stderr


def test_anthropic_needs_no_base_url(host: Host) -> None:
    _params(host, {**PARAMS, "config/llm_provider": "anthropic", "config/llm_model": "claude-opus-5-5",
                   "secret/llm_api_key": "sk-ant-api03-" + "x" * 40})  # fmt: skip

    result = host.run("fetch-secrets.sh")

    assert result.returncode == 0, result.stderr
    config = (host.run_dir / "config.env").read_text()
    assert "LLM_PROVIDER=anthropic\nLLM_MODEL=claude-opus-5-5\n" in config and "LLM_BASE_URL" not in config


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"secret/llm_api_key": None}, "secret/llm_api_key"),  # a provider without its key
        ({"config/llm_provider": None}, "config/llm_provider"),  # a key without a provider
        ({"config/llm_provider": "fake"}, "config/llm_provider"),  # off is no parameters at all
        ({"config/llm_base_url": "http://api.groq.com/openai/v1"}, "config/llm_base_url"),  # HTTPS only
        ({"config/llm_base_url": None}, "config/llm_base_url"),
        ({"config/llm_model": "gpt oss; rm -rf /"}, "config/llm_model"),
        ({"secret/llm_api_key": "gsk_short"}, "secret/llm_api_key"),
        ({"secret/llm_api_key": "gsk_" + "k" * 40 + "\"$(reboot)"}, "secret/llm_api_key"),
    ],
)
def test_incomplete_or_malformed_model_parameters_write_nothing(
    host: Host, change: dict[str, str | None], named: str
) -> None:
    values = {**PARAMS, **GROQ, **change}
    _params(host, {k: v for k, v in values.items() if v is not None})

    result = host.run("fetch-secrets.sh")

    assert result.returncode == 1
    assert named in result.stderr
    assert GROQ["secret/llm_api_key"] not in result.stdout + result.stderr
    assert not (host.run_dir / "config.env").exists() and not (host.run_dir / "llm.env").exists()


# --- install-host.sh -----------------------------------------------------------------------------


def test_install_host_is_idempotent_and_installs_no_guard_of_its_own(host: Host) -> None:
    host.install(NEW)

    first = host.run("install-host.sh", release=NEW)
    calls = len(host.calls())
    second = host.run("install-host.sh", release=NEW)

    assert first.returncode == 0 and second.returncode == 0, first.stderr + second.stderr
    again = host.calls()[calls:]
    assert "systemctl|daemon-reload" not in again  # units unchanged
    assert not any(call.startswith("agent|") for call in again)  # agent configuration unchanged
    agent = (host.root / "agent.json").read_text()
    assert '"ADA/acceptance"' in agent and '"/ada/acceptance/host"' in agent
    assert not (host.systemd / "ada-imds-guard.service").exists()  # host-level, from the user data
    enabled = json.loads((host.stub_state / "systemd.json").read_text())["enabled"]
    assert "ada-stack.service" in enabled and "ada-secrets.service" in enabled
