"""Admission control: a bound on concurrent memory-heavy operations, across all processes.

Three kinds of operation hold most of the server's memory while they run: **training** (an
explicit training in the API, the training step of an ML job in a worker), **upload**
processing (parsing, the Parquet copy, profiling) and analytical **queries** (direct queries
and the execution step of analysis jobs). Each kind has a number of slots
(``ADMISSION_*_SLOTS``) and runs only while it holds one, so no more of them run at once than
there are slots, however many requests and jobs arrive. That bounds how many heavy steps
hold memory at once, not how much each holds: that depends on each step's own limits, which
do not cover everything (docs/security.md, section 8).

Slots live in the broker's Redis (``ADMISSION_STORE=redis``, required in production), one
hash per kind holding each holder's lease expiry, so the API and every worker draw on the
same slots. Taking, renewing and returning a slot are each one Lua script, timed by the Redis
server's clock. A process that dies stops renewing, and its slot frees itself when the lease
runs out (``ADMISSION_LEASE_SECONDS``). The memory store keeps slots per process (tests, or
one process without Redis).

Admission fails closed:

* **Redis unreachable**: nothing is admitted; there is no local fallback. A request answers
  ``503 SERVER_BUSY`` once Redis has been unreachable for 5 seconds (or its wait is over); a
  job keeps trying for its whole wait.
* **A lease that cannot be confirmed**: a holder renews every third of a lease and counts its
  lease from the start of its last confirmed renewal, never later than the expiry Redis
  stored. When only a third of the lease is left without a confirmation, or a renewal finds
  the lease gone, the permit is **revoked**: the heavy step running under it is killed
  (app/core/isolation.py) and the operation answers ``SERVER_BUSY``. Another process can
  take the slot only once the lease has run out, after the step was stopped. Every call to
  Redis is waited for only until its caller's deadline (``_StoreCall``): a call that blocks
  beyond the socket timeouts cannot delay a revocation or a request's 5 seconds.
* **Redis lost or changed its state**: each kind's leases live in one hash with no expiry,
  together with the time admissions reopen and the ``run_id`` of the Redis server process that
  wrote it. When the hash is missing (deleted, evicted, flushed, lost in a restart) or was
  written by another server process (a restart, a restored or rolled-back copy, a promoted
  replica), the first acquisition or renewal pauses that kind's admissions for one lease.
  Every old holder whose lease is missing finds out at its next renewal and is stopped before
  the pause ends; one whose lease survived keeps it.
* **An upgrade** is drained: the running release's processes stop and the new ones start
  only once no lease is left (``app.core.admission_status``, ``infrastructure/aws/bin/deploy.sh``).
  Two versions side by side, and recovering Redis's state while they run, are not supported;
  holders are also written, prefixed ``v2:``, into the sorted set the previous version used,
  and its holders are counted, only so that an accidental overlap cannot admit beyond the
  slots.

A request waits for a slot at most ``ADMISSION_REQUEST_WAIT_SECONDS``; a job waits at most
``ADMISSION_JOB_WAIT_SECONDS`` and stops when it is cancelled or reaches its deadline
(checked before the first attempt, every 2 seconds while waiting, right after admission and
during heavy steps). Waiting is not first come, first served: waiters retry with backoff
and any of them may get a freed slot. A thread holds at most one slot at a time (enforced),
so slots cannot deadlock. Slots are anonymous tokens; they carry no user or data. What these
guarantees assume, and where they end: docs/security.md.
"""

import contextvars
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import Any, Literal, NoReturn, Protocol

import redis

from app.core.config import Settings
from app.core.counters import KEY_PREFIX, REDIS_TIMEOUT_SECONDS
from app.core.errors import AppError

logger = logging.getLogger(__name__)

Kind = Literal["training", "upload", "query"]
KINDS: tuple[Kind, ...] = ("training", "upload", "query")
RETRY_AFTER_SECONDS = 10
# A request stops waiting this soon once Redis cannot be reached (a job keeps waiting).
STORE_DOWN_REQUEST_SECONDS = 5.0
_FIRST_POLL, _MAX_POLL = 0.1, 1.0  # seconds between attempts while waiting
_STOP_CHECK_INTERVAL = 2.0  # a job's cancellation check reads the database
_RENEW_RETRY_SECONDS = 1.0  # between renewal attempts while Redis cannot be reached
_ANSWER_POLL_SECONDS = 0.05  # how often a caller waiting for the store checks its deadline
_RELEASE_WAIT_SECONDS = 1.0  # a slot's return is not waited for longer (the lease ends anyway)
# Store calls in flight per process. Beyond it a call is not started and counts as Redis
# unreachable: blocked calls cannot pile up threads, and nothing is admitted.
MAX_STORE_CALLS = 16
_store_calls = threading.BoundedSemaphore(MAX_STORE_CALLS)


class ServerBusyError(AppError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "SERVER_BUSY"
    message = "The server is busy with other large operations. Try again shortly."

    def __init__(self, kind: Kind) -> None:
        super().__init__(details={"operation": kind, "retry_after_seconds": RETRY_AFTER_SECONDS})
        self.headers = {"Retry-After": str(RETRY_AFTER_SECONDS)}


class AdmissionInterruptedError(AppError):
    """A job stopped (cancelled, or past its deadline) while waiting or in a heavy step."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, code=code)


class PermitStoreError(Exception):
    """The shared store could not be reached."""


class PermitStore(Protocol):
    def acquire(self, kind: Kind, token: str, capacity: int, lease_seconds: float) -> bool: ...

    def renew(self, kind: Kind, token: str, lease_seconds: float) -> bool: ...

    def release(self, kind: Kind, token: str) -> None: ...

    def holders(self, kind: Kind) -> int: ...


# Every script: KEYS[1] = the kind's hash, KEYS[2] = the previous version's sorted set for
# the kind. The hash holds "server" (the run_id of the Redis process that last wrote it),
# "opens" (when admissions reopen) and one "t:<token>" field per holder (its expiry), and it
# never expires: losing it means losing all of it, so a partial loss is a complete one.
_STATE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local server = string.match(redis.call('INFO', 'server'), 'run_id:(%w+)')
if not server then
  return redis.error_reply('ADMISSION_NO_RUN_ID')
end
local function pause_if_changed(lease)
  if redis.call('HGET', KEYS[1], 'server') ~= server
      or redis.call('HGET', KEYS[1], 'opens') == false then
    -- Missing, or written by another Redis server process: leases may be missing.
    redis.call('HSET', KEYS[1], 'server', server,
               'opens', string.format('%.6f', now + lease))
    redis.log(redis.LOG_WARNING,
              'ada admission: ' .. KEYS[1] .. ' not written by this server: admissions pause')
    return true
  end
  return false
end
"""
# ARGV = token, capacity, lease (seconds). Expired holders are dropped first, so a crashed
# process's slot is free once its lease has run out.
_ACQUIRE = (
    _STATE
    + """
local lease = tonumber(ARGV[3])
if pause_if_changed(lease) then
  return 0
end
if now < tonumber(redis.call('HGET', KEYS[1], 'opens')) then
  return 0
end
local field = 't:' .. ARGV[1]
local live, mine = 0, false
local all = redis.call('HGETALL', KEYS[1])
for i = 1, #all, 2 do
  if string.sub(all[i], 1, 2) == 't:' then
    if tonumber(all[i + 1]) <= now then
      redis.call('HDEL', KEYS[1], all[i])
    elseif all[i] == field then
      mine = true
    else
      live = live + 1
    end
  end
end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
for _, member in ipairs(redis.call('ZRANGEBYSCORE', KEYS[2], '(' .. now, '+inf')) do
  if string.sub(member, 1, 3) ~= 'v2:' then
    live = live + 1  -- a holder of the previous version
  end
end
if not mine and live >= tonumber(ARGV[2]) then
  return 0
end
redis.call('HSET', KEYS[1], field, string.format('%.6f', now + lease))
redis.call('ZADD', KEYS[2], now + lease, 'v2:' .. ARGV[1])
redis.call('EXPIRE', KEYS[2], math.ceil(2 * lease))
return 1
"""
)
# ARGV = token, lease. A renewal that finds the state changed starts the pause too; it keeps
# a lease that survived, and never creates one that is gone.
_RENEW = (
    _STATE
    + """
local lease = tonumber(ARGV[2])
pause_if_changed(lease)
local field = 't:' .. ARGV[1]
local expiry = redis.call('HGET', KEYS[1], field)
if expiry == false or tonumber(expiry) <= now then
  return 0
end
redis.call('HSET', KEYS[1], field, string.format('%.6f', now + lease))
redis.call('ZADD', KEYS[2], now + lease, 'v2:' .. ARGV[1])
redis.call('EXPIRE', KEYS[2], math.ceil(2 * lease))
return 1
"""
)
_RELEASE = """
redis.call('HDEL', KEYS[1], 't:' .. ARGV[1])
redis.call('ZREM', KEYS[2], 'v2:' .. ARGV[1])
return 1
"""
_HOLDERS = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local live = 0
local all = redis.call('HGETALL', KEYS[1])
for i = 1, #all, 2 do
  if string.sub(all[i], 1, 2) == 't:' and tonumber(all[i + 1]) > now then
    live = live + 1
  end
end
for _, member in ipairs(redis.call('ZRANGEBYSCORE', KEYS[2], '(' .. now, '+inf')) do
  if string.sub(member, 1, 3) ~= 'v2:' then
    live = live + 1
  end
end
return live
"""


class RedisPermitStore:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client
        self._acquire = client.register_script(_ACQUIRE)
        self._renew = client.register_script(_RENEW)
        self._release = client.register_script(_RELEASE)
        self._holders = client.register_script(_HOLDERS)

    @classmethod
    def from_url(cls, url: str) -> "RedisPermitStore":
        return cls(
            redis.Redis.from_url(
                url,
                socket_timeout=REDIS_TIMEOUT_SECONDS,
                socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
            )
        )

    @staticmethod
    def key(kind: Kind) -> str:
        return f"{KEY_PREFIX}admission:v2:{kind}"

    @staticmethod
    def legacy_key(kind: Kind) -> str:
        """The previous version's sorted set (kept in step for processes of that version)."""
        return f"{KEY_PREFIX}admission:{kind}"

    def _keys(self, kind: Kind) -> list[str]:
        return [self.key(kind), self.legacy_key(kind)]

    def acquire(self, kind: Kind, token: str, capacity: int, lease_seconds: float) -> bool:
        return bool(self._call(self._acquire, self._keys(kind), token, capacity, lease_seconds))

    def renew(self, kind: Kind, token: str, lease_seconds: float) -> bool:
        return bool(self._call(self._renew, self._keys(kind), token, lease_seconds))

    def release(self, kind: Kind, token: str) -> None:
        self._call(self._release, self._keys(kind), token)

    def holders(self, kind: Kind) -> int:
        return int(self._call(self._holders, self._keys(kind)))

    def _call(self, script: Any, keys: list[str], *args: object) -> Any:
        try:
            return script(keys=keys, args=list(args))
        except redis.RedisError as exc:
            raise PermitStoreError(type(exc).__name__) from None


class MemoryPermitStore:
    """The same slots within one process (tests, or a single process without Redis)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict[Kind, dict[str, float]] = {kind: {} for kind in KINDS}

    def acquire(self, kind: Kind, token: str, capacity: int, lease_seconds: float) -> bool:
        with self._lock:
            leases = self._live(kind)
            if token not in leases and len(leases) >= capacity:
                return False
            leases[token] = self._clock() + lease_seconds
            return True

    def renew(self, kind: Kind, token: str, lease_seconds: float) -> bool:
        with self._lock:
            leases = self._live(kind)
            if token not in leases:
                return False
            leases[token] = self._clock() + lease_seconds
            return True

    def release(self, kind: Kind, token: str) -> None:
        with self._lock:
            self._leases[kind].pop(token, None)

    def holders(self, kind: Kind) -> int:
        with self._lock:
            return len(self._live(kind))

    def _live(self, kind: Kind) -> dict[str, float]:
        now = self._clock()
        leases = self._leases[kind]
        for token in [t for t, expiry in leases.items() if expiry <= now]:
            del leases[token]
        return leases


class Permit:
    """A held slot. Heavy steps run inside ``step()`` and stop at once when it is revoked."""

    def __init__(self, kind: Kind) -> None:
        self.kind = kind
        self.reason: str | None = None  # why it was revoked: "lost" or "unconfirmed"
        self._lock = threading.Lock()
        self._revoked = threading.Event()
        self._idle = threading.Event()  # set while no heavy step runs
        self._idle.set()
        self._steps = 0

    @property
    def revoked(self) -> bool:
        return self._revoked.is_set()

    @property
    def idle(self) -> threading.Event:
        return self._idle

    @contextmanager
    def step(self) -> Iterator[threading.Event]:
        """A heavy step: it must watch the event and, once set, stop before leaving."""
        with self._lock:
            if self._revoked.is_set():
                raise ServerBusyError(self.kind)
            self._steps += 1
            self._idle.clear()
        try:
            yield self._revoked
        finally:
            with self._lock:
                self._steps -= 1
                if self._steps == 0:
                    self._idle.set()

    def revoke(self, reason: str) -> None:
        with self._lock:
            if not self._revoked.is_set():
                self.reason = reason
                self._revoked.set()


class _StoreCall:
    """One call to the store, on its own thread.

    A call can block longer than the socket timeouts (resolving the name of a Redis host
    that is gone took about 3 s per call in the failure tests), so callers wait for it only
    until their own deadline; a late answer is ignored.
    """

    def __init__(self, function: Callable[[], Any], started: float) -> None:
        self.started = started
        self._finished = threading.Event()
        self._answer: list[Any] = []
        self._lock = threading.Lock()
        self._on_late: Callable[[Any], None] | None = None
        self._places = _store_calls
        if not self._places.acquire(blocking=False):
            # MAX_STORE_CALLS are blocked already: this one is not started (and so counts as
            # Redis unreachable for its caller: nothing is admitted on it).
            self._answer.append(PermitStoreError("too many store calls outstanding"))
            self._finished.set()
            return
        # In a copy of the caller's context, like the renewer: its log lines carry the request.
        thread = threading.Thread(
            target=contextvars.copy_context().run, args=(self._run, function), daemon=True
        )
        thread.name = "admission-store"
        thread.start()

    def _run(self, function: Callable[[], Any]) -> None:
        try:
            try:
                self._answer.append(function())
            except BaseException as exc:  # handed to the caller by result()
                self._answer.append(exc)
            with self._lock:
                self._finished.set()
                on_late = self._on_late
            if on_late is not None:
                try:
                    on_late(self._answer[0])
                except Exception as exc:  # never let it escape the thread
                    logger.error(
                        "admission_late_answer_failed", extra={"error_type": type(exc).__name__}
                    )
        finally:
            self._places.release()

    def abandon(self, on_late: Callable[[Any], None]) -> None:
        """The caller stops waiting: ``on_late(answer)`` runs once the answer comes, or now."""
        with self._lock:
            if not self._finished.is_set():
                self._on_late = on_late
                return
        on_late(self._answer[0])

    def answered(self, give_up: Callable[[], bool]) -> bool:
        """Wait for the answer until ``give_up()`` is true; whether it came."""
        while not self._finished.wait(_ANSWER_POLL_SECONDS):
            if give_up():
                return False
        return True

    def result(self) -> Any:
        answer = self._answer[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@dataclass
class _Lease:
    """When a holder renews, and when it must give up its slot."""

    seconds: float
    expires: float  # the earliest the store can let the lease run out (local clock)
    next_renewal: float

    @classmethod
    def confirmed(cls, seconds: float, at: float) -> "_Lease":
        return cls(seconds, at + seconds, at + seconds / 3)

    @property
    def stop_by(self) -> float:
        # A third of a lease before it can run out: time enough to kill the step.
        return self.expires - self.seconds / 3


@dataclass(frozen=True)
class _JobWait:
    seconds: float
    stop: Callable[[], Any]  # None, or an object with .code and .message


_job_wait: contextvars.ContextVar[_JobWait | None] = contextvars.ContextVar(
    "admission_job_wait", default=None
)
_held: contextvars.ContextVar[Permit | None] = contextvars.ContextVar(
    "admission_held", default=None
)


@contextmanager
def waiting_as_job(seconds: float, stop: Callable[[], Any]) -> Iterator[None]:
    """Within this block (a job's workflow), wait longer and stop when the job must stop."""
    marker = _job_wait.set(_JobWait(seconds, stop))
    try:
        yield
    finally:
        _job_wait.reset(marker)


def current_permit() -> Permit | None:
    """The slot this thread holds, if any (heavy steps stop when it is revoked)."""
    return _held.get()


def job_stop_check() -> Callable[[], Any] | None:
    """The running job's stop check (None outside a job): returns None or a reason."""
    job = _job_wait.get()
    return job.stop if job else None


def raise_if_stopping(stop: Callable[[], Any]) -> None:
    reason = stop()
    if reason is not None:
        raise AdmissionInterruptedError(reason.code, reason.message)


def _wait_for(event: threading.Event, seconds: float) -> bool:
    return event.wait(max(seconds, 0.0))


class Admission:
    def __init__(
        self,
        settings: Settings,
        store: PermitStore,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wait: Callable[[threading.Event, float], bool] = _wait_for,
    ) -> None:
        self._settings = settings
        self._store = store
        self._clock = clock
        self._sleep = sleep
        self._wait = wait
        self._warned_at = float("-inf")

    def slots(self, kind: Kind) -> int:
        s = self._settings
        return {"training": s.admission_training_slots, "upload": s.admission_upload_slots,
                "query": s.admission_query_slots}[kind]  # fmt: skip

    @contextmanager
    def hold(self, kind: Kind) -> Iterator[Permit | None]:
        """Run the block while holding one of the kind's slots (waiting for one if needed)."""
        if not self._settings.admission_enabled:
            yield None
            return
        held = _held.get()
        if held is not None:  # a second slot could wait on the first one forever
            raise RuntimeError(f"already holding a {held.kind} slot; one slot per thread")
        token = uuid.uuid4().hex
        lease = self._settings.admission_lease_seconds
        waited, confirmed_at = self._acquire(kind, token, lease)
        # With the request or job in the log context: how long each one waited for its slot.
        logger.info(
            "admission_granted", extra={"operation": kind, "waited_seconds": round(waited, 3)}
        )
        permit = Permit(kind)
        done = threading.Event()
        # In a copy of the caller's context: its log lines carry the request or job.
        keeper = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self.keep, permit, token, _Lease.confirmed(lease, confirmed_at), done),
            name=f"admission-{kind}",
            daemon=True,
        )
        marker = _held.set(permit)
        try:
            keeper.start()
            yield permit
        except Exception as exc:
            if permit.revoked and not isinstance(exc, ServerBusyError | AdmissionInterruptedError):
                raise ServerBusyError(kind) from exc
            raise
        finally:
            _held.reset(marker)
            done.set()
            if keeper.ident is not None:  # started
                keeper.join(timeout=REDIS_TIMEOUT_SECONDS * 4)
            self._release_quietly(kind, token)
            logger.info(
                "admission_released",
                extra={"operation": kind, "held_seconds": round(self._clock() - confirmed_at, 3)},
            )

    def keep(self, permit: Permit, token: str, lease: _Lease, done: threading.Event) -> None:
        """Renew the lease until ``done``; revoke the permit when it cannot be confirmed."""
        call: _StoreCall | None = None
        while not done.is_set():
            now = self._clock()
            if now >= lease.stop_by:
                self._revoke(permit, "unconfirmed", lease)
                return
            if call is None:
                if now < lease.next_renewal:
                    if self._wait(done, min(lease.next_renewal, lease.stop_by) - now):
                        return
                    continue  # the deadline is checked again first
                call = _StoreCall(lambda: self._store.renew(permit.kind, token, lease.seconds), now)
            # Waited for until the deadline at most: a renewal that hangs cannot delay the
            # revocation (the loop revokes once the deadline has passed).
            if not call.answered(lambda: done.is_set() or self._clock() >= lease.stop_by):
                continue
            attempt, finished, call = call.started, call, None
            try:
                renewed = finished.result()
            except Exception as exc:  # unreachable, or anything else: not confirmed
                if not isinstance(exc, PermitStoreError):
                    logger.error(
                        "admission_renewal_failed", extra={"error_type": type(exc).__name__}
                    )
                self._warn("renew")
                lease.next_renewal = self._clock() + _RENEW_RETRY_SECONDS
                continue
            if not renewed:
                self._revoke(permit, "lost", lease)
                return
            lease.expires = attempt + lease.seconds
            lease.next_renewal = attempt + lease.seconds / 3

    def _revoke(self, permit: Permit, reason: str, lease: _Lease) -> None:
        permit.revoke(reason)
        logger.error("admission_revoked", extra={"operation": permit.kind, "reason": reason})
        # The step is killed by its own thread (app/core/isolation.py); it must have stopped
        # before the lease can run out and another process take the slot.
        if self._wait(permit.idle, lease.expires - self._clock()):
            logger.warning(
                "admission_step_stopped",
                extra={
                    "operation": permit.kind,
                    "seconds_to_spare": round(lease.expires - self._clock(), 1),
                },
            )
        else:
            logger.critical("admission_stop_overdue", extra={"operation": permit.kind})

    def _acquire(self, kind: Kind, token: str, lease: int) -> tuple[float, float]:
        """Wait for a slot: (seconds waited, when the granting attempt started)."""
        job = _job_wait.get()
        limit = job.seconds if job else self._settings.admission_request_wait_seconds
        capacity = self.slots(kind)
        started = self._clock()
        call: _StoreCall | None = None
        try:
            if job is not None:
                raise_if_stopping(job.stop)  # cancelled before it started waiting
            next_stop_check = started + _STOP_CHECK_INTERVAL
            unreachable_since: float | None = None
            poll = _FIRST_POLL
            while True:
                if call is None:
                    call = _StoreCall(
                        lambda: self._store.acquire(kind, token, capacity, lease), self._clock()
                    )
                attempt = call.started
                # No answer within STORE_DOWN_REQUEST_SECONDS counts as unreachable; the same
                # call is waited for again next time rather than repeated.
                give_up_at = min(attempt + STORE_DOWN_REQUEST_SECONDS, started + limit)
                if job is None and unreachable_since is not None:  # a request's 5 s, in all
                    give_up_at = min(give_up_at, unreachable_since + STORE_DOWN_REQUEST_SECONDS)
                answered = call.answered(partial(self._reached, give_up_at))
                granted = reachable = False
                if answered:
                    finished, call = call, None
                    with suppress(PermitStoreError):
                        granted, reachable = bool(finished.result()), True
                if reachable:
                    unreachable_since = None
                else:
                    self._warn("acquire")
                    unreachable_since = attempt if unreachable_since is None else unreachable_since
                if granted:
                    if job is not None:
                        raise_if_stopping(job.stop)  # cancelled while it waited
                    return self._clock() - started, attempt
                now = self._clock()
                store_down = unreachable_since is not None
                if (
                    job is None
                    and unreachable_since is not None
                    and now - unreachable_since >= STORE_DOWN_REQUEST_SECONDS
                ):
                    self._reject(kind, now - started, "store_unavailable")
                if job is not None and now >= next_stop_check:
                    raise_if_stopping(job.stop)
                    next_stop_check = now + _STOP_CHECK_INTERVAL
                remaining = started + limit - now
                if remaining <= 0:
                    self._reject(kind, now - started, "store_unavailable" if store_down else "busy")
                self._sleep(min(poll, remaining))
                poll = min(poll * 2, _MAX_POLL)
        except BaseException:
            if call is not None:  # an attempt still in flight: a late grant goes back at once
                call.abandon(partial(self._return_late_grant, kind, token))
            self._release_quietly(kind, token)  # an attempt whose reply was lost may hold it
            raise

    def _return_late_grant(self, kind: Kind, token: str, answer: Any) -> None:
        # Runs on the call's own thread when a grant arrives after its caller gave up.
        if answer is True:
            logger.warning("admission_late_grant_returned", extra={"operation": kind})
            self._store.release(kind, token)

    def _reached(self, moment: float) -> bool:
        return self._clock() >= moment

    def _reject(self, kind: Kind, waited: float, reason: str) -> NoReturn:
        logger.warning(
            "admission_rejected",
            extra={"operation": kind, "waited": round(waited, 1), "reason": reason},
        )
        raise ServerBusyError(kind)

    def _release_quietly(self, kind: Kind, token: str) -> None:
        # Waited for briefly only: a slot that is not returned frees itself after its lease.
        started = self._clock()
        call = _StoreCall(lambda: self._store.release(kind, token), started)
        if not call.answered(lambda: self._clock() >= started + _RELEASE_WAIT_SECONDS):
            self._warn("release")
            return
        try:
            call.result()
        except PermitStoreError:
            self._warn("release")

    def _warn(self, operation: str) -> None:
        now = self._clock()
        if now - self._warned_at >= 60:  # at most once a minute while Redis is unreachable
            self._warned_at = now
            logger.warning("admission_store_unavailable", extra={"store_operation": operation})


_instances: dict[tuple[object, ...], Admission] = {}
_instances_lock = threading.Lock()


def get_admission(settings: Settings) -> Admission:
    """The process's admission control for these settings (shared by all its threads)."""
    url = settings.celery_broker_url.get_secret_value() if settings.celery_broker_url else ""
    shared = settings.admission_enabled and settings.admission_store == "redis"
    key = (shared, url if shared else "", settings.admission_enabled,
           settings.admission_training_slots, settings.admission_upload_slots,
           settings.admission_query_slots, settings.admission_request_wait_seconds,
           settings.admission_lease_seconds)  # fmt: skip
    with _instances_lock:
        admission = _instances.get(key)
        if admission is None:
            store: PermitStore = RedisPermitStore.from_url(url) if shared else MemoryPermitStore()
            admission = _instances[key] = Admission(settings, store)
        return admission
