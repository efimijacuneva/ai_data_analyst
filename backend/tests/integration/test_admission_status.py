"""The deployment's view of admission state (real Redis, database 15): drained or not, and the
previous key layout removed only when nothing holds a lease."""

import json
import time

import pytest
import redis

from app.core import admission_status
from app.core.admission import RedisPermitStore
from tests.integration import test_admission_redis as redis_tests

client = redis_tests.client  # the same fixture: database 15, admissions open


def _legacy_holder(client: redis.Redis, token: str, lease: int = 30) -> None:
    client.set(admission_status.LEGACY_MARKER, "0")  # the previous version's admissions open
    legacy = client.register_script(redis_tests.LEGACY_ACQUIRE)
    keys = [RedisPermitStore.legacy_key("upload"), admission_status.LEGACY_MARKER]
    assert legacy(keys=keys, args=[token, 1, lease]) == 1


def test_status_counts_live_leases_of_both_layouts(client: redis.Redis) -> None:
    store = RedisPermitStore(client)
    assert store.acquire("training", "new", capacity=1, lease_seconds=30)
    _legacy_holder(client, "old")

    state = admission_status.status(client)

    assert state["kinds"]["training"] == {"live": 1, "legacy_live": 0, "paused_seconds": 0}
    assert state["kinds"]["upload"] == {"live": 0, "legacy_live": 1, "paused_seconds": 0}
    assert not state["drained"]
    assert admission_status.LEGACY_MARKER in state["legacy_keys"]


def test_wait_drained_returns_once_the_last_lease_ends(client: redis.Redis) -> None:
    store = RedisPermitStore(client)
    assert store.acquire("query", "stopped-process", capacity=2, lease_seconds=1)  # not renewed

    started = time.monotonic()
    state = admission_status.wait_drained(client, timeout_seconds=10, poll_seconds=0.1)

    assert state["drained"]
    assert 0.8 < time.monotonic() - started < 3


def test_wait_drained_gives_up_at_its_timeout(client: redis.Redis) -> None:
    assert RedisPermitStore(client).acquire("query", "live", capacity=2, lease_seconds=30)

    assert admission_status.main(["wait-drained", "--timeout", "0.3"], client) == 1


@pytest.mark.parametrize("holder", ["this layout", "the previous layout"])
def test_cleanup_refuses_while_any_lease_is_live(client: redis.Redis, holder: str) -> None:
    if holder == "this layout":
        assert RedisPermitStore(client).acquire("training", "new", capacity=1, lease_seconds=30)
        client.set(admission_status.LEGACY_MARKER, "0")
    else:
        _legacy_holder(client, "old")

    assert admission_status.cleanup_legacy(client) is None
    assert client.exists(admission_status.LEGACY_MARKER)  # nothing was removed


def test_cleanup_removes_only_the_previous_layout(
    client: redis.Redis,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _legacy_holder(client, "old", lease=2)
    time.sleep(2.3)  # its lease ran out (its set lives on for another 2 s): drained
    hashes = [RedisPermitStore.key(kind) for kind in ("training", "upload", "query")]

    assert admission_status.main(["cleanup-legacy"], client) == 0

    assert json.loads(capsys.readouterr().out) == {"removed": 2, "refused": False}
    assert not client.exists(admission_status.LEGACY_MARKER, RedisPermitStore.legacy_key("upload"))
    assert client.exists(*hashes) == 3  # this layout's state is untouched
    assert admission_status.status(client)["legacy_keys"] == []


def test_open_waits_out_the_pause_of_a_new_redis_and_takes_no_slot(client: redis.Redis) -> None:
    client.delete(RedisPermitStore.key("upload"))  # as on a new or restarted Redis
    assert admission_status.status(client)["kinds"]["upload"]["paused_seconds"] is None

    started = time.monotonic()
    state = admission_status.open_admissions(
        client, lease_seconds=2, timeout_seconds=10, poll_seconds=0.1
    )

    assert state["open"]
    assert state["drained"]  # nothing was granted to get there
    assert 1.8 < time.monotonic() - started < 4  # the one-lease pause, waited out
    assert RedisPermitStore(client).acquire("upload", "first", capacity=1, lease_seconds=30)


def test_open_gives_up_at_its_timeout(client: redis.Redis) -> None:
    client.delete(RedisPermitStore.key("query"))
    started = time.monotonic()

    state = admission_status.open_admissions(
        client, lease_seconds=30, timeout_seconds=0.5, poll_seconds=0.1
    )

    assert not state["open"]
    assert 0 < state["kinds"]["query"]["paused_seconds"] <= 30
    assert time.monotonic() - started < 2
