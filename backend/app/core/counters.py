"""Fixed-window counters shared by the API and the workers (rate limits, LLM usage).

Counters live in the Redis instance that already serves as the Celery broker (key prefix
``ada:``), so every API process and every worker sees the same counts; no new
infrastructure is needed. Without a broker (tests, a single local process) an in-process
store with the same semantics is used; its counts are per process.

A window starts with the first increment and expires as a whole (``INCR`` then ``EXPIRE
... NX`` in one transaction): simple, atomic and memory-bounded. The trade-off of fixed
windows (up to twice the limit across a window boundary) is acceptable for abuse
protection; it is documented in docs/security.md.
"""

import threading
import time
from collections.abc import Callable
from typing import Protocol

import redis

from app.core.config import Settings

KEY_PREFIX = "ada:"
# Short timeouts: a slow counter store must never make a request slow.
REDIS_TIMEOUT_SECONDS = 0.5


class CounterStoreError(Exception):
    """The store could not be reached; callers decide whether to fail open or closed."""


class CounterStore(Protocol):
    def increment(self, key: str, window_seconds: int) -> int:
        """Add one to ``key`` (a new window starts at the first increment); return the count."""
        ...

    def get(self, key: str) -> tuple[int, int]:
        """(current count, seconds until the window ends); (0, 0) if there is no window."""
        ...

    def reset(self, key: str) -> None: ...


class MemoryCounterStore:
    """In-process counters (tests and processes without a broker)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, float]] = {}  # key -> (count, expires at)

    def increment(self, key: str, window_seconds: int) -> int:
        with self._lock:
            count, expires = self._live(key)
            if count == 0:
                expires = self._clock() + window_seconds
            self._windows[key] = (count + 1, expires)
            return count + 1

    def get(self, key: str) -> tuple[int, int]:
        with self._lock:
            count, expires = self._live(key)
            return count, max(0, int(expires - self._clock() + 0.999)) if count else 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._windows.pop(key, None)

    def _live(self, key: str) -> tuple[int, float]:
        count, expires = self._windows.get(key, (0, 0.0))
        if count and self._clock() >= expires:
            del self._windows[key]
            return 0, 0.0
        return count, expires


class RedisCounterStore:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    @classmethod
    def from_url(cls, url: str) -> "RedisCounterStore":
        return cls(
            redis.Redis.from_url(
                url,
                socket_timeout=REDIS_TIMEOUT_SECONDS,
                socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
            )
        )

    def increment(self, key: str, window_seconds: int) -> int:
        try:
            with self._client.pipeline(transaction=True) as pipe:
                pipe.incr(KEY_PREFIX + key)
                pipe.expire(KEY_PREFIX + key, window_seconds, nx=True)
                count, _ = pipe.execute()
        except redis.RedisError as exc:
            raise CounterStoreError(type(exc).__name__) from None
        return int(count)

    def get(self, key: str) -> tuple[int, int]:
        try:
            with self._client.pipeline(transaction=True) as pipe:
                pipe.get(KEY_PREFIX + key)
                pipe.ttl(KEY_PREFIX + key)
                raw, ttl = pipe.execute()
        except redis.RedisError as exc:
            raise CounterStoreError(type(exc).__name__) from None
        return (int(raw), max(0, int(ttl))) if raw is not None else (0, 0)

    def reset(self, key: str) -> None:
        try:
            self._client.delete(KEY_PREFIX + key)
        except redis.RedisError as exc:
            raise CounterStoreError(type(exc).__name__) from None


def build_counter_store(settings: Settings) -> CounterStore:
    """The broker's Redis when it is one (the Compose default), else in-process counters."""
    url = settings.celery_broker_url.get_secret_value() if settings.celery_broker_url else ""
    if url.startswith(("redis://", "rediss://")):
        return RedisCounterStore.from_url(url)
    return MemoryCounterStore()
