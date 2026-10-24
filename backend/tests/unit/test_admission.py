"""Admission control: slots per kind of heavy operation, waiting, rejection and recovery."""

import itertools
import logging
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import pytest
import redis
from pydantic import ValidationError

from app.core.admission import (
    Admission,
    AdmissionInterruptedError,
    MemoryPermitStore,
    Permit,
    PermitStoreError,
    RedisPermitStore,
    ServerBusyError,
    _Lease,
    get_admission,
    waiting_as_job,
)
from app.core.config import Settings
from app.core.logging import bind_context, request_id_var
from tests.conftest import make_settings
from tests.process_helpers import wait_until


def _admission(**overrides: object) -> Admission:
    values: dict[str, object] = {"admission_request_wait_seconds": 5} | overrides
    return Admission(make_settings(**values), MemoryPermitStore())


def _run_in_threads(count: int, work: Any) -> list[BaseException | None]:
    errors: list[BaseException | None] = [None] * count

    def run(index: int) -> None:
        try:
            work(index)
        except BaseException as exc:  # collected for the assertions
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return errors


class _Concurrency:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.now = self.peak = 0

    def __enter__(self) -> None:
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)

    def __exit__(self, *_: object) -> None:
        with self.lock:
            self.now -= 1


@pytest.mark.parametrize(("kind", "slots"), [("training", 1), ("upload", 1), ("query", 2)])
def test_a_kind_runs_at_most_its_slots_at_once(kind: Any, slots: int) -> None:
    admission = _admission(admission_query_slots=2)
    running = _Concurrency()

    def work(_: int) -> None:
        with admission.hold(kind), running:
            time.sleep(0.15)

    assert _run_in_threads(5, work) == [None] * 5  # all five ran, one after the other or two
    assert running.peak == slots


def test_kinds_have_separate_slots() -> None:
    admission = _admission(admission_request_wait_seconds=0)

    def other_kind(index: int) -> None:
        with admission.hold(("upload", "query")[index]):
            pass

    with admission.hold("training"):  # a training does not keep uploads or queries waiting
        assert _run_in_threads(2, other_kind) == [None, None]


def test_a_full_kind_answers_server_busy_after_the_wait() -> None:
    admission = _admission(admission_request_wait_seconds=1)
    holding, done = threading.Event(), threading.Event()

    def holder() -> None:
        with admission.hold("training"):
            holding.set()
            done.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    holding.wait(5)
    started = time.monotonic()
    with pytest.raises(ServerBusyError) as caught, admission.hold("training"):
        pass  # pragma: no cover - never admitted
    waited = time.monotonic() - started
    done.set()
    thread.join(5)

    assert 0.9 <= waited < 3
    assert caught.value.status_code == 503
    assert caught.value.code == "SERVER_BUSY"
    assert caught.value.details == {"operation": "training", "retry_after_seconds": 10}
    assert caught.value.headers == {"Retry-After": "10"}
    with admission.hold("training"):  # free again once the holder finished
        pass


def test_a_waiting_request_gets_the_slot_when_it_frees() -> None:
    admission = _admission(admission_request_wait_seconds=10)
    order: list[str] = []

    def first() -> None:
        with admission.hold("training"):
            order.append("first in")
            time.sleep(0.4)
            order.append("first out")

    thread = threading.Thread(target=first)
    thread.start()
    time.sleep(0.1)
    with admission.hold("training"):
        order.append("second in")
    thread.join(5)

    assert order == ["first in", "first out", "second in"]


def test_one_slot_per_thread_so_slots_cannot_deadlock() -> None:
    admission = _admission()
    with (
        admission.hold("training"),
        pytest.raises(RuntimeError, match="one slot per thread"),
        admission.hold("query"),
    ):
        pass  # pragma: no cover
    with admission.hold("query"):  # the first slot was released properly
        pass


def _fail_while_holding(admission: Admission, store: MemoryPermitStore) -> None:
    with admission.hold("upload"):
        assert store.holders("upload") == 1
        raise ValueError("parsing failed")


def test_a_failure_inside_returns_the_slot() -> None:
    store = MemoryPermitStore()
    admission = Admission(make_settings(), store)

    with pytest.raises(ValueError, match="parsing failed"):
        _fail_while_holding(admission, store)

    assert store.holders("upload") == 0


def test_switched_off_admission_never_waits() -> None:
    store = MemoryPermitStore()
    admission = Admission(make_settings(admission_enabled=False), store)
    with admission.hold("training"), admission.hold("training"):  # no slot, no per-thread rule
        assert store.holders("training") == 0


def test_a_crashed_holders_slot_frees_itself_after_its_lease() -> None:
    clock = [1000.0]
    store = MemoryPermitStore(clock=lambda: clock[0])
    assert store.acquire("training", "crashed", capacity=1, lease_seconds=30)  # never released

    assert not store.acquire("training", "next", capacity=1, lease_seconds=30)
    clock[0] += 29.9
    assert not store.acquire("training", "next", capacity=1, lease_seconds=30)
    clock[0] += 0.2  # the lease ran out: nobody renewed it
    assert store.acquire("training", "next", capacity=1, lease_seconds=30)
    assert not store.renew("training", "crashed", lease_seconds=30)  # it cannot come back


def test_holders_renew_their_lease_while_they_work() -> None:
    renewals: list[float] = []

    class CountingStore(MemoryPermitStore):
        def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
            renewals.append(time.monotonic())
            return super().renew(kind, token, lease_seconds)

    store = CountingStore()
    admission = Admission(make_settings(), store)
    assert store.acquire("query", "t", capacity=1, lease_seconds=1)
    done, permit = threading.Event(), Permit("query")
    lease = _Lease.confirmed(0.3, time.monotonic())
    thread = threading.Thread(target=admission.keep, args=(permit, "t", lease, done))
    thread.start()
    time.sleep(0.75)
    done.set()
    thread.join(2)

    assert len(renewals) >= 2  # every lease/3 seconds
    assert not permit.revoked


@dataclass
class _Stop:
    code: str = "JOB_CANCELLED"
    message: str = "The job was cancelled."


def test_a_job_waits_longer_than_a_request_and_stops_when_cancelled() -> None:
    admission = _admission(admission_request_wait_seconds=0)
    holding, done = threading.Event(), threading.Event()

    def holder() -> None:
        with admission.hold("training"):
            holding.set()
            done.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    holding.wait(5)
    with pytest.raises(ServerBusyError), admission.hold("training"):
        pass  # pragma: no cover - a request does not wait (0 s here)
    checks: list[float] = []

    def stop() -> _Stop | None:
        checks.append(time.monotonic())
        return _Stop() if len(checks) >= 2 else None  # cancelled on the second check

    started = time.monotonic()
    with (
        waiting_as_job(60, stop),
        pytest.raises(AdmissionInterruptedError) as caught,
        admission.hold("training"),
    ):
        pass  # pragma: no cover
    done.set()
    thread.join(5)

    assert caught.value.code == "JOB_CANCELLED"
    assert time.monotonic() - started < 10  # stopped waiting, long before the job's 60 s


def test_every_slot_logs_its_wait_and_how_long_it_was_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    admission = _admission()

    with caplog.at_level(logging.INFO), admission.hold("query"):
        time.sleep(0.05)

    [granted] = [vars(r) for r in caplog.records if r.message == "admission_granted"]
    [released] = [vars(r) for r in caplog.records if r.message == "admission_released"]
    assert granted["operation"] == released["operation"] == "query"
    assert 0 <= granted["waited_seconds"] < 1
    assert released["held_seconds"] >= 0.05


def test_the_renewer_runs_in_the_callers_context() -> None:
    seen: list[str | None] = []

    class Recording(MemoryPermitStore):
        def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
            seen.append(request_id_var.get())  # on the renewer's own thread
            return False  # lost: revoked at once

    admission = Admission(make_settings(admission_lease_seconds=5), Recording())

    with bind_context(request_id="req-42"), admission.hold("query") as permit:
        assert permit is not None
        assert wait_until(lambda: permit.revoked, 5)

    assert seen == ["req-42"]  # so its log lines carry the request (or the job)


def test_get_admission_shares_one_instance_per_configuration() -> None:
    settings = make_settings()
    assert get_admission(settings) is get_admission(settings.model_copy())
    assert get_admission(settings) is not get_admission(
        settings.model_copy(update={"admission_query_slots": 3})
    )
    assert isinstance(get_admission(settings)._store, MemoryPermitStore)  # ADMISSION_STORE=memory
    shared = make_settings(admission_store="redis", celery_broker_url="redis://127.0.0.1:1/0")
    assert isinstance(get_admission(shared)._store, RedisPermitStore)


def test_admission_settings_defaults_and_bounds() -> None:
    settings = make_settings()
    assert settings.admission_enabled
    assert (
        settings.admission_training_slots,
        settings.admission_upload_slots,
        settings.admission_query_slots,
    ) == (1, 1, 2)
    assert (settings.admission_request_wait_seconds, settings.admission_job_wait_seconds) == (
        30, 600,
    )  # fmt: skip
    for field, value in (("admission_query_slots", 0), ("admission_lease_seconds", 1)):
        with pytest.raises(ValidationError):
            make_settings(**{field: value})
    with pytest.raises(ValidationError, match="ADMISSION_JOB_WAIT_SECONDS"):
        make_settings(admission_job_wait_seconds=1100)  # + 120 s training >= the 1200 s limit
    assert isinstance(make_settings(admission_job_wait_seconds=1000), Settings)


# --- deterministic timing: a clock that only moves when the code sleeps or waits -------------


class _FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.0)

    def wait(self, event: threading.Event, seconds: float) -> bool:
        if not event.is_set():
            self.now += max(seconds, 0.0)
        return event.is_set()


class _ScriptedStore(MemoryPermitStore):
    """The memory store with failures injected: each call takes the next scripted outcome.

    acquire: "ok", "down" (unreachable), "lost-reply" (done in the store, answer lost).
    renew: "ok", "down", "lost" (lease gone), "crash" (an unexpected error), "done" (ok, and
    the holder finishes: the end of the script).
    """

    def __init__(
        self,
        time: _FakeTime,
        *,
        acquire: list[str] | None = None,
        renew: list[str] | None = None,
        default_acquire: str = "ok",
        done: threading.Event | None = None,
    ) -> None:
        super().__init__(clock=time.clock)
        self.time = time
        self.acquire_script, self.renew_script = list(acquire or []), list(renew or [])
        self.default_acquire = default_acquire
        self.done = done or threading.Event()
        self.acquire_calls: list[float] = []
        self.renew_calls: list[float] = []

    def acquire(self, kind: Any, token: str, capacity: int, lease_seconds: float) -> bool:
        self.acquire_calls.append(self.time.now)
        outcome = self.acquire_script.pop(0) if self.acquire_script else self.default_acquire
        if outcome == "down":
            raise PermitStoreError("ConnectionError")
        granted = super().acquire(kind, token, capacity, lease_seconds)
        if outcome == "lost-reply":
            raise PermitStoreError("TimeoutError")
        return granted

    def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
        self.renew_calls.append(self.time.now)
        outcome = self.renew_script.pop(0) if self.renew_script else "done"
        if outcome == "down":
            raise PermitStoreError("TimeoutError")
        if outcome == "crash":
            raise RuntimeError("unexpected")
        if outcome == "lost":
            return False
        if outcome == "done":
            self.done.set()
        return super().renew(kind, token, lease_seconds)


def _timed(store: MemoryPermitStore, fake: _FakeTime, **overrides: object) -> Admission:
    return Admission(
        make_settings(**overrides), store, clock=fake.clock, sleep=fake.sleep, wait=fake.wait
    )


def _reasons(caplog: pytest.LogCaptureFixture, message: str) -> list[str]:
    return [getattr(r, "reason", "") for r in caplog.records if r.message == message]


# --- Redis unreachable: nothing is admitted, there is no local fallback -----------------------


def test_unreachable_redis_admits_nothing_and_a_request_gives_up_after_5_seconds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _FakeTime()
    client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.1, socket_timeout=0.1)
    admission = Admission(
        make_settings(admission_request_wait_seconds=30),
        RedisPermitStore(client),  # nothing listens on port 1: every attempt is refused
        clock=fake.clock,
        sleep=fake.sleep,
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ServerBusyError) as caught:
        admission._acquire("training", "t", 30)

    assert 5 <= fake.now - 1000 < 6  # Redis is down, not busy: not the whole 30 s wait
    assert caught.value.code == "SERVER_BUSY"
    assert caught.value.headers == {"Retry-After": "10"}
    assert "admission_store_unavailable" in caplog.text
    assert _reasons(caplog, "admission_rejected") == ["store_unavailable"]


def test_a_process_that_cannot_reach_the_store_never_runs_beside_the_holder() -> None:
    shared = MemoryPermitStore()  # the slots both processes see

    class Partitioned(MemoryPermitStore):
        def acquire(self, kind: Any, token: str, capacity: int, lease_seconds: float) -> bool:
            raise PermitStoreError("ConnectionError")

    api = Admission(make_settings(admission_request_wait_seconds=0), shared)
    worker = Admission(make_settings(admission_request_wait_seconds=0), Partitioned())
    running = _Concurrency()

    def in_the_worker(_: int) -> None:
        with worker.hold("training"), running:
            pass  # pragma: no cover - never admitted

    with api.hold("training"), running:
        [while_held] = _run_in_threads(1, in_the_worker)
    [while_free] = _run_in_threads(1, in_the_worker)  # free, but it cannot know that

    assert isinstance(while_held, ServerBusyError)
    assert isinstance(while_free, ServerBusyError)
    assert running.peak == 1
    assert shared.holders("training") == 0


def test_a_job_keeps_trying_while_redis_is_down_and_is_admitted_once_it_is_back() -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake, acquire=["down"] * 20)
    admission = _timed(store, fake)
    checks: list[float] = []

    def stop() -> None:
        checks.append(fake.now)

    with waiting_as_job(600, stop):
        waited, granted_at = admission._acquire("training", "job-1", 30)

    assert store.holders("training") == 1
    assert len(store.acquire_calls) == 21
    assert waited > 5  # longer than a request would have tried
    assert checks[0] <= store.acquire_calls[0]  # cancellation checked before the first try
    assert checks[-1] >= granted_at  # and once more after the slot was granted
    assert all(later - earlier >= 2 for earlier, later in itertools.pairwise(checks[1:-1]))


def test_a_job_fails_server_busy_after_its_whole_wait_when_redis_stays_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake, default_acquire="down")
    admission = _timed(store, fake)

    with (
        caplog.at_level(logging.WARNING),
        waiting_as_job(600, lambda: None),
        pytest.raises(ServerBusyError),
    ):
        admission._acquire("training", "job-1", 30)

    assert 600 <= fake.now - 1000 < 602
    assert store.holders("training") == 0
    assert _reasons(caplog, "admission_rejected") == ["store_unavailable"]


def test_a_lost_reply_neither_leaks_nor_doubles_the_slot() -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake, acquire=["lost-reply"])  # granted, but the answer was lost
    admission = _timed(store, fake, admission_request_wait_seconds=30)

    admission._acquire("upload", "token", 30)  # the retry with the same token: the same slot

    assert len(store.acquire_calls) == 2
    assert store.holders("upload") == 1


def test_giving_up_returns_a_slot_that_a_lost_reply_granted() -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake, default_acquire="lost-reply")
    admission = _timed(store, fake, admission_request_wait_seconds=30)

    with pytest.raises(ServerBusyError):
        admission._acquire("upload", "token", 30)

    assert store.holders("upload") == 0  # released on the way out, not left for a lease


# --- cancellation around the acquisition ---------------------------------------------------


def test_a_job_cancelled_before_it_waits_never_asks_for_a_slot() -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake)
    admission = _timed(store, fake)

    with (
        waiting_as_job(600, _Stop),
        pytest.raises(AdmissionInterruptedError) as caught,
        admission.hold("training"),
    ):
        pass  # pragma: no cover

    assert caught.value.code == "JOB_CANCELLED"
    assert store.acquire_calls == []


def test_a_job_cancelled_while_its_slot_was_granted_gives_it_back_and_never_runs() -> None:
    fake = _FakeTime()
    store = _ScriptedStore(fake)
    admission = _timed(store, fake)
    answers = iter([None, _Stop()])  # not cancelled yet; cancelled by the time it was granted
    ran: list[bool] = []

    with (
        waiting_as_job(600, lambda: next(answers)),
        pytest.raises(AdmissionInterruptedError),
        admission.hold("training"),
    ):
        ran.append(True)  # pragma: no cover

    assert ran == []
    assert len(store.acquire_calls) == 1
    assert store.holders("training") == 0


# --- leases: renewal, revocation, and whether the step stopped in time ---------------------


def _keep(
    renewals: list[str], *, step_running: bool = False
) -> tuple[Permit, _ScriptedStore, _FakeTime]:
    """Run a holder's renewer (30 s lease, confirmed at 1000) until it finishes or revokes."""
    fake = _FakeTime()
    done = threading.Event()
    store = _ScriptedStore(fake, renew=renewals, done=done)
    assert store.acquire("training", "token", capacity=1, lease_seconds=30)
    permit = Permit("training")
    step: Any = permit.step() if step_running else nullcontext()
    with step:  # a heavy step that keeps running whatever happens
        _timed(store, fake).keep(permit, "token", _Lease.confirmed(30, fake.now), done)
    return permit, store, fake


def test_a_holder_renews_every_third_of_its_lease() -> None:
    permit, store, _ = _keep(["ok", "ok", "ok"])

    assert store.renew_calls == [1010.0, 1020.0, 1030.0, 1040.0]
    assert not permit.revoked


def test_a_lease_found_gone_revokes_the_permit_at_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        permit, store, fake = _keep(["ok", "lost"])

    assert permit.revoked
    assert permit.reason == "lost"
    assert store.renew_calls == [1010.0, 1020.0]
    assert fake.now == 1020.0  # no step was running: nothing to wait for
    [stopped] = [r for r in caplog.records if r.message == "admission_step_stopped"]
    assert stopped.seconds_to_spare == 20.0  # type: ignore[attr-defined]  # lease ran to 1040


def test_unconfirmed_renewals_revoke_a_third_of_a_lease_before_it_can_run_out() -> None:
    permit, store, fake = _keep(["down"] * 100)

    assert permit.reason == "unconfirmed"
    # Confirmed at 1000, so the store cannot let the lease run out before 1030. Retried every
    # second from 1010; at 1020 the step must stop (no renewal is attempted at that point).
    assert store.renew_calls == [1010.0 + second for second in range(10)]
    assert fake.now == 1020.0


def test_a_renewal_that_succeeds_again_extends_the_lease() -> None:
    permit, store, fake = _keep(["down"] * 5 + ["ok"] + ["down"] * 100)

    assert permit.reason == "unconfirmed"
    assert fake.now == 1035.0  # confirmed at 1015: the lease lasts to 1045, stop by 1035
    assert max(store.renew_calls) < 1035.0


def test_an_unexpected_renewal_error_counts_as_unconfirmed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        permit, _, fake = _keep(["crash"] * 100)

    assert permit.reason == "unconfirmed"
    assert fake.now == 1020.0
    assert "admission_renewal_failed" in caplog.text


def test_a_step_still_running_when_the_lease_can_run_out_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        permit, _, fake = _keep(["lost"], step_running=True)

    assert permit.revoked
    assert fake.now == 1030.0  # waited for the step until the lease could run out
    assert [r.message for r in caplog.records if r.levelno == logging.CRITICAL] == [
        "admission_stop_overdue"
    ]


def test_a_revoked_permit_starts_no_heavy_step() -> None:
    permit = Permit("upload")
    permit.revoke("lost")

    with pytest.raises(ServerBusyError) as caught, permit.step():
        pass  # pragma: no cover

    assert caught.value.details == {"operation": "upload", "retry_after_seconds": 10}
    assert permit.idle.is_set()


def _fail_after_revocation(admission: Admission, error: Exception) -> None:
    with admission.hold("query") as permit:
        assert permit is not None
        permit.revoke("lost")
        raise error


def test_a_failure_after_revocation_answers_busy_but_a_cancellation_stays_one() -> None:
    admission = _admission()

    with pytest.raises(ServerBusyError) as busy:
        _fail_after_revocation(admission, ValueError("the killed step"))
    with pytest.raises(AdmissionInterruptedError):
        _fail_after_revocation(
            admission, AdmissionInterruptedError("JOB_CANCELLED", "The job was cancelled.")
        )

    assert isinstance(busy.value.__cause__, ValueError)
    assert admission._store.holders("query") == 0


# --- store calls that hang (an unreachable host can block name resolution for seconds) -------


class _Hanging(MemoryPermitStore):
    """The memory store, except the named calls block until the test lets them go."""

    def __init__(self, *calls: str) -> None:
        super().__init__()
        self.calls = calls
        self.unblock = threading.Event()

    def _hang(self, name: str) -> None:
        if name in self.calls:
            self.unblock.wait(30)
            raise PermitStoreError("TimeoutError")

    def acquire(self, kind: Any, token: str, capacity: int, lease_seconds: float) -> bool:
        self._hang("acquire")
        return super().acquire(kind, token, capacity, lease_seconds)

    def renew(self, kind: Any, token: str, lease_seconds: float) -> bool:
        self._hang("renew")
        return super().renew(kind, token, lease_seconds)

    def release(self, kind: Any, token: str) -> None:
        self._hang("release")
        super().release(kind, token)


def test_a_renewal_that_hangs_cannot_delay_the_revocation() -> None:
    store = _Hanging("renew")
    admission = Admission(make_settings(), store)
    permit, done = Permit("training"), threading.Event()
    assert store.acquire("training", "token", capacity=1, lease_seconds=30)
    started = time.monotonic()
    try:
        # A 1.5 s lease: renewal due at 0.5 s (it hangs), the step must stop by 1.0 s.
        admission.keep(permit, "token", _Lease.confirmed(1.5, started), done)
        elapsed = time.monotonic() - started
    finally:
        store.unblock.set()

    assert permit.reason == "unconfirmed"
    assert 0.95 <= elapsed < 1.3  # on time, although the renewal never answered


def test_an_acquisition_that_hangs_counts_as_unreachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.core import admission as module

    monkeypatch.setattr(module, "STORE_DOWN_REQUEST_SECONDS", 0.5)
    monkeypatch.setattr(module, "_RELEASE_WAIT_SECONDS", 0.2)
    store = _Hanging("acquire", "release")
    admission = Admission(make_settings(admission_request_wait_seconds=30), store)
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING), pytest.raises(ServerBusyError):
            admission._acquire("upload", "token", 30)
        elapsed = time.monotonic() - started
    finally:
        store.unblock.set()

    # Given up after the request's limit for an unreachable store, plus the bounded release.
    assert 0.5 <= elapsed < 1.2
    assert _reasons(caplog, "admission_rejected") == ["store_unavailable"]


def test_slow_failures_do_not_stretch_a_requests_5_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import admission as module

    monkeypatch.setattr(module, "STORE_DOWN_REQUEST_SECONDS", 0.5)

    class SlowlyFailing(MemoryPermitStore):  # each attempt fails after 0.3 s (a slow lookup)
        def acquire(self, kind: Any, token: str, capacity: int, lease_seconds: float) -> bool:
            time.sleep(0.3)
            raise PermitStoreError("ConnectionError")

    admission = Admission(make_settings(admission_request_wait_seconds=30), SlowlyFailing())
    started = time.monotonic()
    with pytest.raises(ServerBusyError):
        admission._acquire("upload", "token", 30)

    # 0.5 s after the first failure began, not after the second slow failure ended (0.7 s).
    assert 0.5 <= time.monotonic() - started < 0.65


def test_store_calls_in_flight_are_bounded_and_the_ones_refused_admit_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import admission as module

    monkeypatch.setattr(module, "STORE_DOWN_REQUEST_SECONDS", 0.3)
    monkeypatch.setattr(module, "_RELEASE_WAIT_SECONDS", 0.1)
    places = threading.BoundedSemaphore(2)
    monkeypatch.setattr(module, "_store_calls", places)
    store = _Hanging("acquire", "release")  # every call blocks: an unreachable Redis host
    admission = Admission(make_settings(admission_request_wait_seconds=30), store)
    try:
        errors = _run_in_threads(6, lambda i: admission._acquire("upload", f"token-{i}", 30))
        blocked = [t for t in threading.enumerate() if t.name == "admission-store"]
    finally:
        store.unblock.set()

    assert all(isinstance(error, ServerBusyError) for error in errors), errors
    assert len(blocked) == 2  # the other calls were never started
    assert store.holders("upload") == 0
    assert wait_until(
        lambda: not any(t.name == "admission-store" for t in threading.enumerate()), 5
    )
    assert places.acquire(blocking=False)  # every place came back once the calls ended
    assert places.acquire(blocking=False)


def test_a_grant_that_arrives_after_its_caller_gave_up_is_returned(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.core import admission as module

    monkeypatch.setattr(module, "STORE_DOWN_REQUEST_SECONDS", 0.3)
    monkeypatch.setattr(module, "_RELEASE_WAIT_SECONDS", 0.1)

    class LateGrant(MemoryPermitStore):  # the grant is made, but only after the caller left
        def __init__(self) -> None:
            super().__init__()
            self.unblock, self.granted = threading.Event(), threading.Event()

        def acquire(self, kind: Any, token: str, capacity: int, lease_seconds: float) -> bool:
            self.unblock.wait(30)
            answer = super().acquire(kind, token, capacity, lease_seconds)
            self.granted.set()
            return answer

    store = LateGrant()
    admission = Admission(make_settings(admission_request_wait_seconds=30), store)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ServerBusyError):
            admission._acquire("upload", "token", 30)
        store.unblock.set()
        assert store.granted.wait(5)

        assert wait_until(lambda: store.holders("upload") == 0, 5)  # given back, not leased
        assert wait_until(lambda: "admission_late_grant_returned" in caplog.text, 5)
