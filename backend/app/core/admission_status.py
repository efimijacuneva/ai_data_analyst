"""Admission state in Redis, for deployments: who holds slots, and the previous key layout.

    python -m app.core.admission_status status                     # JSON, exit 0
    python -m app.core.admission_status open [--timeout S]          # 0 open, 1 still paused
    python -m app.core.admission_status wait-drained [--timeout S]  # 0 drained, 1 not yet
    python -m app.core.admission_status cleanup-legacy             # 0 done, 1 refused

Upgrades are **drained**: every API and worker process of the running release stops before
any process of the new one starts (``infrastructure/aws/bin/deploy.sh``). Two releases
side by side, and recovering Redis's state while they run, are not supported. The bridge to the
previous layout in ``app.core.admission`` only keeps an accidental overlap from admitting
beyond the slots.

``wait-drained`` waits until no live lease is left in either layout (a stopped process's lease
runs out within ``ADMISSION_LEASE_SECONDS``). ``cleanup-legacy`` removes the previous layout's
keys (the marker and its sorted sets) only while no live lease of either layout exists, and
never touches this layout's state.

``open`` starts, for every kind whose state is missing or was written by another Redis server
(a new or restarted Redis), the one-lease pause the first acquisition would start, and waits
until every pause is over: run after starting Redis, before declaring a release ready, so that
the first requests do not meet it. It never takes a slot (it asks with capacity 0).
"""

import argparse
import json
import sys
import time
from typing import Any, cast

import redis

from app.core.admission import KINDS, RedisPermitStore
from app.core.config import get_settings
from app.core.counters import KEY_PREFIX, REDIS_TIMEOUT_SECONDS

LEGACY_MARKER = f"{KEY_PREFIX}admission:marker"

# KEYS: for each kind its hash and the previous layout's sorted set, then the marker.
# Returns per kind {live leases in the hash, live holders of the previous layout, the pause
# left in ms (-1: the state is missing or another server's, so the next acquisition starts
# one)}, then the list of previous-layout keys present. One script: one consistent view.
_STATUS = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local server = string.match(redis.call('INFO', 'server'), 'run_id:(%w+)')
local out = {}
local present = {}
for i = 1, #KEYS - 1, 2 do
  local live, legacy = 0, 0
  local all = redis.call('HGETALL', KEYS[i])
  for j = 1, #all, 2 do
    if string.sub(all[j], 1, 2) == 't:' and tonumber(all[j + 1]) > now then
      live = live + 1
    end
  end
  for _, member in ipairs(redis.call('ZRANGEBYSCORE', KEYS[i + 1], '(' .. now, '+inf')) do
    if string.sub(member, 1, 3) ~= 'v2:' then
      legacy = legacy + 1
    end
  end
  if redis.call('EXISTS', KEYS[i + 1]) == 1 then
    table.insert(present, KEYS[i + 1])
  end
  local paused = -1
  local opens = redis.call('HGET', KEYS[i], 'opens')
  if opens and redis.call('HGET', KEYS[i], 'server') == server then
    paused = math.max(0, math.floor((tonumber(opens) - now) * 1000))
  end
  table.insert(out, {live, legacy, paused})
end
if redis.call('EXISTS', KEYS[#KEYS]) == 1 then
  table.insert(present, KEYS[#KEYS])
end
return {out, present}
"""
# Same KEYS. Deletes the previous layout's keys only if no live lease of either layout exists.
_CLEANUP = _STATUS.replace(
    "return {out, present}",
    """for _, counts in ipairs(out) do
  if counts[1] > 0 or counts[2] > 0 then
    return -1
  end
end
local removed = 0
for _, key in ipairs(present) do
  removed = removed + redis.call('DEL', key)
end
return removed""",
)


def _keys() -> list[str]:
    keys: list[str] = []
    for kind in KINDS:
        keys += [RedisPermitStore.key(kind), RedisPermitStore.legacy_key(kind)]
    return [*keys, LEGACY_MARKER]


def status(client: redis.Redis) -> dict[str, Any]:
    counts, present = cast(list[Any], client.eval(_STATUS, len(_keys()), *_keys()))
    kinds = {kind: {"live": int(live), "legacy_live": int(legacy),
                    "paused_seconds": None if int(paused) < 0 else int(paused) / 1000}
             for kind, (live, legacy, paused) in zip(KINDS, counts, strict=True)}  # fmt: skip
    return {
        "kinds": kinds,
        "drained": all(v["live"] == 0 and v["legacy_live"] == 0 for v in kinds.values()),
        "open": all(v["paused_seconds"] == 0 for v in kinds.values()),
        "legacy_keys": sorted(k.decode() if isinstance(k, bytes) else k for k in present),
    }


def open_admissions(
    client: redis.Redis, lease_seconds: float, timeout_seconds: float, *, poll_seconds: float = 1.0
) -> dict[str, Any]:
    store = RedisPermitStore(client)
    deadline = time.monotonic() + timeout_seconds
    while True:
        for kind in KINDS:  # capacity 0: starts a pause where one is due, never grants
            store.acquire(kind, "admission-status-open", capacity=0, lease_seconds=lease_seconds)
        state = status(client)
        if state["open"] or time.monotonic() >= deadline:
            return state
        time.sleep(poll_seconds)


def wait_drained(
    client: redis.Redis, timeout_seconds: float, *, poll_seconds: float = 1.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while True:
        state = status(client)
        if state["drained"] or time.monotonic() >= deadline:
            return state
        time.sleep(poll_seconds)


def cleanup_legacy(client: redis.Redis) -> int | None:
    """Previous-layout keys removed, or None when a live lease exists (nothing removed)."""
    removed = int(cast(int, client.eval(_CLEANUP, len(_keys()), *_keys())))
    return None if removed < 0 else removed


def _client() -> redis.Redis:
    settings = get_settings()
    url = settings.celery_broker_url.get_secret_value() if settings.celery_broker_url else ""
    if not url.startswith(("redis://", "rediss://")):
        raise SystemExit("CELERY_BROKER_URL is not a Redis URL")
    return redis.Redis.from_url(
        url,
        socket_timeout=REDIS_TIMEOUT_SECONDS * 4,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS * 4,
    )


def _out(result: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(result) + "\n")  # one JSON line for the deployment script


def main(argv: list[str] | None = None, client: redis.Redis | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    opening = sub.add_parser("open")
    opening.add_argument("--timeout", type=float, default=90.0)
    wait = sub.add_parser("wait-drained")
    wait.add_argument("--timeout", type=float, default=60.0)
    sub.add_parser("cleanup-legacy")
    args = parser.parse_args(argv)
    client = client or _client()
    if args.command == "status":
        _out(status(client))
        return 0
    if args.command == "open":
        state = open_admissions(client, get_settings().admission_lease_seconds, args.timeout)
        _out(state)
        return 0 if state["open"] else 1
    if args.command == "wait-drained":
        state = wait_drained(client, args.timeout)
        _out(state)
        return 0 if state["drained"] else 1
    removed = cleanup_legacy(client)
    _out({"removed": removed, "refused": removed is None})
    return 1 if removed is None else 0


if __name__ == "__main__":
    sys.exit(main())
