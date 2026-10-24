"""Admission slots in the real Redis (database 15): shared by processes, leases, recovery.

Losing or changing Redis's state is simulated without touching the Redis service: by deleting
this test database's admission keys, by recording another server process as their writer (as
after a restart or a restored copy), by putting back an older copy of a key, and with a store
whose renewals fail while other "processes" still reach Redis. Steps run in real child
processes.
"""

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import redis

from app.core.admission import KINDS, Admission, PermitStoreError, RedisPermitStore, ServerBusyError
from app.core.isolation import run_isolated, start_fork_server
from tests import isolation_targets as targets
from tests.conftest import _required_env, make_settings
from tests.process_helpers import Watch, gone, pids

LEASE = 5  # seconds: the shortest lease the settings allow

# The previous version's acquisition, as a process still running that version would call it.
LEGACY_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local lease = tonumber(ARGV[3])
local opens = redis.call('GET', KEYS[2])
if opens == false then
  redis.call('SET', KEYS[2], string.format('%.6f', now + lease))
  return 0
end
if now < tonumber(opens) then
  return 0
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZSCORE', KEYS[1], ARGV[1]) == false
    and redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  return 0
end
redis.call('ZADD', KEYS[1], now + lease, ARGV[1])
redis.call('EXPIRE', KEYS[1], math.ceil(2 * lease))
return 1
"""


def _clean(client: redis.Redis) -> None:
    for key in client.scan_iter("ada:admission:*"):
        client.delete(key)


def _server(client: redis.Redis) -> str:
    return str(cast(dict[str, Any], client.info("server"))["run_id"])


def _open(client: redis.Redis, *kinds: Any) -> None:
    """Admissions open: this server wrote the state and no pause is running."""
    for kind in kinds or KINDS:
        client.hset(RedisPermitStore.key(kind), mapping={"server": _server(client), "opens": "0"})


def _redis_now(client: redis.Redis) -> float:
    seconds, microseconds = cast(tuple[int, int], client.time())
    return seconds + microseconds / 1_000_000


@pytest.fixture
def client() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(
        _required_env("TEST_REDIS_URL"), socket_timeout=2, socket_connect_timeout=2
    )
    _clean(client)
    _open(client)
    yield client
    _clean(client)


def test_separate_processes_share_the_slots(client: redis.Redis) -> None:
    api, worker = RedisPermitStore(client), RedisPermitStore(client)  # two processes' stores

    assert api.acquire("query", "api-1", capacity=2, lease_seconds=30)
    assert worker.acquire("query", "worker-1", capacity=2, lease_seconds=30)
    assert not worker.acquire("query", "worker-2", capacity=2, lease_seconds=30)
    assert api.holders("query") == 2
    api.release("query", "api-1")
    assert worker.acquire("query", "worker-2", capacity=2, lease_seconds=30)
    assert not api.acquire("training", "x", capacity=0, lease_seconds=30)  # kinds are separate


def test_concurrent_acquisitions_never_exceed_the_capacity(client: redis.Redis) -> None:
    granted: list[bool] = []
    lock, start = threading.Lock(), threading.Barrier(20)

    def contend(index: int) -> None:
        store = RedisPermitStore(client)
        start.wait(5)
        result = store.acquire("upload", f"token-{index}", capacity=3, lease_seconds=30)
        with lock:
            granted.append(result)

    threads = [threading.Thread(target=contend, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert granted.count(True) == 3  # one Lua script per attempt: no race between check and add
    assert RedisPermitStore(client).holders("upload") == 3


def test_a_crashed_holders_slot_frees_itself_after_its_lease(client: redis.Redis) -> None:
    crashed, survivor = RedisPermitStore(client), RedisPermitStore(client)
    assert crashed.acquire("training", "crashed", capacity=1, lease_seconds=1)  # never released

    assert not survivor.acquire("training", "next", capacity=1, lease_seconds=30)
    time.sleep(1.3)  # Redis's own clock decides the expiry, whatever the processes' clocks say
    assert survivor.acquire("training", "next", capacity=1, lease_seconds=30)
    assert not crashed.renew("training", "crashed", lease_seconds=30)  # it cannot come back


def test_renewing_keeps_the_slot(client: redis.Redis) -> None:
    holder, other = RedisPermitStore(client), RedisPermitStore(client)
    assert holder.acquire("query", "long", capacity=1, lease_seconds=1)

    time.sleep(0.6)
    assert holder.renew("query", "long", lease_seconds=2)
    time.sleep(0.7)  # past the first lease, within the renewed one
    assert not other.acquire("query", "short", capacity=1, lease_seconds=30)
    assert holder.acquire("query", "long", capacity=1, lease_seconds=30)  # a holder can re-take
    assert not holder.renew("query", "never-held", lease_seconds=30)


def test_a_released_slot_is_not_brought_back_by_a_late_renewal(client: redis.Redis) -> None:
    store = RedisPermitStore(client)
    assert store.acquire("query", "token", capacity=1, lease_seconds=30)
    store.release("query", "token")

    assert not store.renew("query", "token", lease_seconds=30)  # arriving after the release
    assert store.holders("query") == 0


def test_slots_are_anonymous_the_state_never_expires_and_the_legacy_copy_does(
    client: redis.Redis,
) -> None:
    store = RedisPermitStore(client)
    assert store.acquire("training", "0123456789abcdef", capacity=1, lease_seconds=30)

    state = cast(dict[bytes, bytes], client.hgetall(RedisPermitStore.key("training")))
    assert sorted(state) == [b"opens", b"server", b"t:0123456789abcdef"]  # times, no user data
    assert state[b"server"].decode() == _server(client)
    assert client.ttl(RedisPermitStore.key("training")) == -1  # lost only with the data
    legacy = RedisPermitStore.legacy_key("training")
    assert client.zrange(legacy, 0, -1) == [b"v2:0123456789abcdef"]
    ttl = cast(int, client.ttl(legacy))
    assert 0 < ttl <= 60  # nothing in the previous version's set outlives two leases


# --- Redis lost or changed its state ---------------------------------------------------------


def test_a_missing_state_pauses_that_kind_for_one_lease(client: redis.Redis) -> None:
    client.delete(RedisPermitStore.key("query"))  # deleted, evicted, or lost with the data
    store = RedisPermitStore(client)

    assert not store.acquire("query", "first", capacity=2, lease_seconds=LEASE)
    opens = float(cast(bytes, client.hget(RedisPermitStore.key("query"), "opens")))
    assert LEASE - 1 <= opens - _redis_now(client) <= LEASE
    assert not store.acquire("query", "second", capacity=2, lease_seconds=LEASE)
    assert store.acquire("upload", "other-kind", capacity=1, lease_seconds=LEASE)  # unaffected
    time.sleep(opens - _redis_now(client) + 0.3)
    assert store.acquire("query", "after", capacity=2, lease_seconds=LEASE)


def test_state_written_by_another_server_pauses_admissions_and_keeps_surviving_leases(
    client: redis.Redis,
) -> None:
    store = RedisPermitStore(client)
    assert store.acquire("training", "holder", capacity=1, lease_seconds=LEASE)
    # As after a restart with the data kept, or a restored copy: another process wrote it.
    client.hset(RedisPermitStore.key("training"), "server", "a-previous-server-process")

    assert not store.acquire("training", "newcomer", capacity=2, lease_seconds=LEASE)  # pause
    assert store.renew("training", "holder", lease_seconds=LEASE)  # its lease survived
    opens = float(cast(bytes, client.hget(RedisPermitStore.key("training"), "opens")))
    time.sleep(LEASE / 2)
    assert store.renew("training", "holder", lease_seconds=LEASE)  # as its renewer would
    time.sleep(opens - _redis_now(client) + 0.3)
    assert not store.acquire("training", "newcomer", capacity=1, lease_seconds=LEASE)  # still held
    store.release("training", "holder")
    assert store.acquire("training", "newcomer", capacity=1, lease_seconds=LEASE)


def _another_process(client: redis.Redis, admitted: list[float], stop: threading.Event) -> None:
    store = RedisPermitStore(client)
    while not stop.is_set():
        if store.acquire("upload", "other", capacity=1, lease_seconds=LEASE):
            admitted.append(time.monotonic())
            return
        time.sleep(0.01)


def _upload_step(client: redis.Redis, tmp_path: Path, store: RedisPermitStore) -> Watch:
    start_fork_server()
    admission = Admission(make_settings(admission_lease_seconds=LEASE), store)

    def upload() -> None:
        with admission.hold("upload"):
            run_isolated(targets.sleep_forever, tmp_path / "pids")

    step = Watch(tmp_path / "pids", upload).start()
    child, _ = pids(tmp_path / "pids")
    assert not gone(child)
    return step


@pytest.mark.parametrize("change", ["lost", "rolled back"])
def test_after_the_state_is_lost_or_rolled_back_the_old_step_stops_before_anything_new(
    client: redis.Redis, tmp_path: Path, change: str
) -> None:
    step = _upload_step(client, tmp_path, RedisPermitStore(client))
    if change == "lost":
        _clean(client)  # Redis restarted empty or was flushed: the lease is gone
    else:  # an older copy came back, from another server process and without this lease
        client.delete(RedisPermitStore.key("upload"), RedisPermitStore.legacy_key("upload"))
        older = {"server": "an-older-server", "opens": "0"}
        client.hset(RedisPermitStore.key("upload"), mapping=older)
    changed_at = time.monotonic()
    admitted: list[float] = []
    stop = threading.Event()
    other = threading.Thread(target=_another_process, args=(client, admitted, stop))
    other.start()  # asks for the slot at once
    step.join()
    other.join(LEASE + 5)
    stop.set()

    assert isinstance(step.error, ServerBusyError)
    assert step.child_gone_when_it_ended
    assert step.ended_at - changed_at < LEASE / 3 + 1  # found out at its next renewal
    assert admitted
    assert admitted[0] > step.ended_at  # the new holder came after the old step had stopped
    assert admitted[0] - changed_at >= LEASE - 0.2  # the pause


class _CutOff(RedisPermitStore):
    """This process cannot reach Redis after admission; other processes still can."""

    def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
        raise PermitStoreError("TimeoutError")

    def release(self, kind: Any, token: str) -> None:
        raise PermitStoreError("TimeoutError")


def test_a_holder_cut_off_from_redis_stops_before_its_lease_runs_out(
    client: redis.Redis, tmp_path: Path
) -> None:
    started = time.monotonic()
    step = _upload_step(client, tmp_path, _CutOff(client))
    admitted: list[float] = []
    stop = threading.Event()
    other = threading.Thread(target=_another_process, args=(client, admitted, stop))
    other.start()
    step.join()
    other.join(LEASE + 5)
    stop.set()

    assert isinstance(step.error, ServerBusyError)
    assert step.child_gone_when_it_ended
    assert step.ended_at - started < LEASE - 1  # a third of the lease to spare
    assert admitted
    assert admitted[0] > step.ended_at
    assert admitted[0] - started >= LEASE - 0.2  # Redis let the lease run out on its own clock


class _Flaky(RedisPermitStore):
    """Renewals fail for a while (a Redis restart, a network blip), then work again."""

    def __init__(self, client: redis.Redis, failing_for: float) -> None:
        super().__init__(client)
        self.until = time.monotonic() + failing_for

    def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
        if time.monotonic() < self.until:
            raise PermitStoreError("ConnectionError")
        return super().renew(kind, token, lease_seconds)


def test_a_short_outage_is_ridden_out_and_the_slot_kept(client: redis.Redis) -> None:
    store = _Flaky(client, failing_for=2.5)  # shorter than the 3.3 s a holder can wait
    admission = Admission(make_settings(admission_lease_seconds=LEASE), store)

    with admission.hold("training") as permit:
        time.sleep(LEASE + 2)  # past the first lease: kept by the renewals after the outage
        assert permit is not None
        assert not permit.revoked
        assert not RedisPermitStore(client).acquire("training", "x", capacity=1, lease_seconds=30)


# --- an upgrade: processes of the previous version and of this one at the same time --------


def test_holders_of_the_previous_version_and_of_this_one_see_each_other(
    client: redis.Redis,
) -> None:
    legacy = client.register_script(LEGACY_ACQUIRE)
    legacy_keys = [RedisPermitStore.legacy_key("training"), "ada:admission:marker"]
    client.set("ada:admission:marker", "0")  # the previous version's admissions are open
    store = RedisPermitStore(client)

    assert legacy(keys=legacy_keys, args=["old-process", 1, 30]) == 1
    assert not store.acquire("training", "new-process", capacity=1, lease_seconds=30)
    assert store.holders("training") == 1  # the old holder counts
    client.zrem(RedisPermitStore.legacy_key("training"), "old-process")  # it finished
    assert store.acquire("training", "new-process", capacity=1, lease_seconds=30)
    assert legacy(keys=legacy_keys, args=["old-process-2", 1, 30]) == 0  # it sees the new one
