"""Fixed-window counters shared by the API and the workers (rate limits, LLM usage).

Counters live in the Redis instance that already serves as the Celery broker (key prefix
``ada:``), so every API process and every worker sees the same counts; no new
infrastructure is needed. Without a broker (tests, a single local process) an in-process
store with the same semantics is used; its counts are per process.

A window starts with the first increment and expires as a whole (``INCR`` then ``EXPIRE
... NX`` in one transaction): simple, atomic and memory-bounded. The trade-off of fixed
windows (up to twice the limit across a window boundary) is acceptable for abuse
protection; it is documented in docs/security.md.

The shared store is never waited for long (``GuardedCounterStore``): the socket timeouts do
not bound every call (resolving the name of a Redis host that is gone took about 3 s in the
failure tests), and a request thread blocked on Redis is one the API cannot serve with.
Rate limits count in the process while Redis is unreachable (``for_rate_limits``); the LLM
usage limit refuses instead (``for_usage_limits``).
"""

import heapq
import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

import redis

from app.core.config import Settings

KEY_PREFIX = "ada:"
# Short timeouts: a slow counter store must never make a request slow.
REDIS_TIMEOUT_SECONDS = 0.5
# How long one call to the shared store is waited for, whatever it is blocked on.
RATE_LIMIT_WAIT_SECONDS = 0.25
USAGE_WAIT_SECONDS = 1.0
# After a failure, rate limits do not ask the shared store again for this long; then one
# request checks whether it is back, while the others keep counting in the process.
BREAKER_SECONDS = 10.0
# Calls in flight per guarded store: beyond it a call fails at once, so calls blocked on an
# unreachable host cannot pile up threads.
MAX_STORE_CALLS = 8
# In-process windows kept at most (about 10 MB), and new windows between sweeps of expired ones.
MEMORY_MAX_KEYS = 50_000
SWEEP_EVERY = 1_000

logger = logging.getLogger(__name__)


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
    """In-process counters (tests, processes without a broker, rate limits while Redis is down).

    Bounded, whatever the number of subjects (addresses, accounts) it sees: every
    ``SWEEP_EVERY`` new windows, and whenever it is full, the expired ones are dropped; at most
    ``max_keys`` windows are kept, and a new one at the limit first drops the tenth that end
    soonest (``counter_windows_evicted``, logged once). An evicted subject counts from zero
    again: a weaker limit for it, never an error.
    """

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, *, max_keys: int = MEMORY_MAX_KEYS
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, float]] = {}  # key -> (count, expires at)
        self._max_keys = max_keys
        self._new_since_sweep = 0
        self._evicted = False

    def increment(self, key: str, window_seconds: int) -> int:
        with self._lock:
            count, expires = self._live(key)
            if count == 0:
                expires = self._clock() + window_seconds
                self._make_room()
            self._windows[key] = (count + 1, expires)
            return count + 1

    def window_count(self) -> int:
        """Windows held now (not ``__len__``: an empty store must stay truthy)."""
        return len(self._windows)

    def _make_room(self) -> None:
        self._new_since_sweep += 1
        full = len(self._windows) >= self._max_keys
        if full or self._new_since_sweep >= SWEEP_EVERY:
            self._new_since_sweep = 0
            now = self._clock()
            for key in [k for k, (_, expires) in self._windows.items() if expires <= now]:
                del self._windows[key]
        if len(self._windows) >= self._max_keys:
            soonest = heapq.nsmallest(
                max(1, self._max_keys // 10), self._windows.items(), key=lambda item: item[1][1]
            )
            for key, _ in soonest:
                del self._windows[key]
            if not self._evicted:
                self._evicted = True
                logger.warning("counter_windows_evicted", extra={"max_keys": self._max_keys})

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


class GuardedCounterStore:
    """A shared store asked with a deadline and a bounded number of calls in flight.

    A call that fails, takes longer than ``wait_seconds`` or finds MAX_STORE_CALLS blocked
    already counts as the store being unreachable: it goes to ``fallback``, or raises
    CounterStoreError without one, and the store is not asked again for
    ``breaker_seconds``. After that the next call asks it again while concurrent ones
    still use the fallback. A late answer is ignored (an increment then counted twice
    only makes a limit stricter).
    """

    def __init__(
        self,
        store: CounterStore,
        *,
        wait_seconds: float,
        breaker_seconds: float = 0.0,
        fallback: CounterStore | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._wait = wait_seconds
        self._breaker = breaker_seconds
        self._fallback = fallback
        self._clock = clock
        self._places = threading.BoundedSemaphore(MAX_STORE_CALLS)
        self._lock = threading.Lock()
        self._down_until: float | None = None  # None: the shared store is in use

    def increment(self, key: str, window_seconds: int) -> int:
        return int(self._call(lambda store: store.increment(key, window_seconds)))

    def get(self, key: str) -> tuple[int, int]:
        count, seconds = self._call(lambda store: store.get(key))
        return int(count), int(seconds)

    def reset(self, key: str) -> None:
        self._call(lambda store: store.reset(key))

    def _call(self, operation: Callable[[CounterStore], Any]) -> Any:
        with self._lock:
            now = self._clock()
            was_down = self._down_until is not None
            use_fallback = self._down_until is not None and now < self._down_until
            if was_down and not use_fallback:
                # This call checks whether the store is back; the others keep falling back.
                self._down_until = now + self._breaker
        if use_fallback:
            return self._fall_back(operation, "breaker_open")
        try:
            answer = self._ask(operation)
        except CounterStoreError as exc:
            with self._lock:
                newly = self._down_until is None
                self._down_until = self._clock() + self._breaker
            if newly:
                logger.warning(
                    "counter_store_unavailable",
                    extra={
                        "error_type": str(exc),
                        "fallback": "process" if self._fallback is not None else "none",
                    },
                )
            return self._fall_back(operation, str(exc))
        if was_down:
            with self._lock:
                self._down_until = None
            logger.info("counter_store_recovered")
        return answer

    def _fall_back(self, operation: Callable[[CounterStore], Any], reason: str) -> Any:
        if self._fallback is None:
            raise CounterStoreError(reason)
        return operation(self._fallback)

    def _ask(self, operation: Callable[[CounterStore], Any]) -> Any:
        if not self._places.acquire(blocking=False):
            raise CounterStoreError("too many store calls outstanding")
        answer: list[Any] = []
        finished = threading.Event()

        def run() -> None:
            try:
                answer.append(operation(self._store))
            except BaseException as exc:  # handed to the caller below
                answer.append(exc)
            finally:
                self._places.release()
                finished.set()

        threading.Thread(target=run, name="counter-store", daemon=True).start()
        if not finished.wait(self._wait):
            raise CounterStoreError("TimeoutError")
        if isinstance(answer[0], BaseException):
            raise answer[0]
        return answer[0]


def for_rate_limits(store: CounterStore) -> CounterStore:
    """Rate limits: a shared store waited for briefly, counted in the process while it is down.

    The process's counts are weaker than shared ones: they start at zero when an outage
    begins, and each API process counts alone (with N processes a limit allows up to N
    times its budget). docs/security.md.
    """
    if isinstance(store, MemoryCounterStore):
        return store  # in the process already: nothing to wait for
    return GuardedCounterStore(
        store,
        wait_seconds=RATE_LIMIT_WAIT_SECONDS,
        breaker_seconds=BREAKER_SECONDS,
        fallback=MemoryCounterStore(),
    )


def for_usage_limits(store: CounterStore) -> CounterStore:
    """The LLM usage limit: waited for briefly, never replaced (it fails closed)."""
    if isinstance(store, MemoryCounterStore):
        return store
    return GuardedCounterStore(store, wait_seconds=USAGE_WAIT_SECONDS)


def build_counter_store(settings: Settings) -> CounterStore:
    """The broker's Redis when it is one (the Compose default), else in-process counters."""
    url = settings.celery_broker_url.get_secret_value() if settings.celery_broker_url else ""
    if url.startswith(("redis://", "rediss://")):
        return RedisCounterStore.from_url(url)
    return MemoryCounterStore()
