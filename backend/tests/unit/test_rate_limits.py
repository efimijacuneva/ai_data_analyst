"""Abuse protection building blocks: counters, rate limits, client address, login throttle,
and the per-user daily LLM limit (no Redis, no network, no real LLM)."""

import datetime as dt
import uuid
from ipaddress import ip_network
from typing import Any

import pytest
import redis

from app.core.counters import (
    KEY_PREFIX,
    CounterStoreError,
    MemoryCounterStore,
    RedisCounterStore,
    build_counter_store,
)
from app.core.rate_limit import (
    Limit,
    LoginThrottle,
    RateLimitedError,
    RateLimiter,
    TooManyLoginAttemptsError,
    client_address,
)
from app.llm.base import StructuredRequest
from app.llm.providers.fake import FakeLLMProvider
from app.llm.usage import UsageLimitedProvider, limit_usage
from app.services.llm_usage import (
    LLMUsageLimiter,
    LLMUsageLimitError,
    LLMUsageUnavailableError,
)
from tests.conftest import make_settings


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class BrokenStore:
    """A counter store whose backend is down."""

    def increment(self, key: str, window_seconds: int) -> int:
        raise CounterStoreError("ConnectionError")

    def get(self, key: str) -> tuple[int, int]:
        raise CounterStoreError("ConnectionError")

    def reset(self, key: str) -> None:
        raise CounterStoreError("ConnectionError")


# --- counters -----------------------------------------------------------------------------------


def test_memory_windows_count_expire_and_reset() -> None:
    clock = Clock()
    store = MemoryCounterStore(clock)

    assert [store.increment("k", 60) for _ in range(3)] == [1, 2, 3]
    clock.now += 59.5
    assert store.get("k") == (3, 1)  # the window started at the first increment
    clock.now += 0.5
    assert store.get("k") == (0, 0)
    assert store.increment("k", 60) == 1  # a new window
    store.reset("k")
    assert store.get("k") == (0, 0)


def test_the_counter_store_follows_the_broker() -> None:
    assert isinstance(build_counter_store(make_settings()), MemoryCounterStore)
    redis_store = build_counter_store(make_settings(celery_broker_url="redis://redis:6379/0"))
    assert isinstance(redis_store, RedisCounterStore)  # no connection is made here
    memory = build_counter_store(make_settings(celery_broker_url="memory://"))
    assert isinstance(memory, MemoryCounterStore)


def test_redis_store_uses_a_prefix_and_an_atomic_window() -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    class Pipeline:
        def __enter__(self) -> "Pipeline":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def __getattr__(self, name: str) -> Any:
            return lambda *args, **kwargs: calls.append((name, args, kwargs))

        def execute(self) -> list[Any]:
            return [4, True] if calls[0][0] == "incr" else [b"4", 17]

    class Client:
        def pipeline(self, *, transaction: bool) -> Pipeline:
            assert transaction is True
            return Pipeline()

        def delete(self, key: str) -> None:
            calls.append(("delete", (key,), {}))

    store = RedisCounterStore(Client())  # type: ignore[arg-type]

    assert store.increment("rl:x", 60) == 4
    assert calls == [
        ("incr", (KEY_PREFIX + "rl:x",), {}),
        ("expire", (KEY_PREFIX + "rl:x", 60), {"nx": True}),  # set once: a fixed window
    ]
    calls.clear()
    assert store.get("rl:x") == (4, 17)
    store.reset("rl:x")
    assert calls[-1] == ("delete", (KEY_PREFIX + "rl:x",), {})


def test_redis_errors_become_counter_store_errors() -> None:
    client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.1)
    store = RedisCounterStore(client)

    for call in (lambda: store.increment("k", 1), lambda: store.get("k"), lambda: store.reset("k")):
        with pytest.raises(CounterStoreError):
            call()


# --- rate limits --------------------------------------------------------------------------------


def test_a_limit_allows_its_budget_then_answers_429_with_retry_after() -> None:
    clock = Clock()
    limiter = RateLimiter(MemoryCounterStore(clock))
    limit = Limit("upload", 3, 3600)

    for _ in range(3):
        limiter.hit(limit, "user-1")
    clock.now += 600
    with pytest.raises(RateLimitedError) as info:
        limiter.hit(limit, "user-1")

    error = info.value
    assert (error.status_code, error.code) == (429, "RATE_LIMITED")
    assert error.headers == {"Retry-After": "3000"}
    assert error.details == {"retry_after_seconds": 3000}
    limiter.hit(limit, "user-2")  # budgets are per subject
    clock.now += 3000
    limiter.hit(limit, "user-1")  # and per window


@pytest.mark.parametrize(
    "limiter", [RateLimiter(MemoryCounterStore(), enabled=False), RateLimiter(BrokenStore())]
)
def test_disabled_or_unreachable_limits_let_requests_through(
    limiter: RateLimiter, caplog: pytest.LogCaptureFixture
) -> None:
    limit = Limit("query", 1, 60)

    for _ in range(5):
        limiter.hit(limit, "u")
    limiter.record(limit, "u")
    limiter.reset(limit, "u")

    assert limiter.blocked_for(limit, "u") == 0


def test_an_unreachable_store_is_logged_without_the_subject(
    caplog: pytest.LogCaptureFixture,
) -> None:
    RateLimiter(BrokenStore()).hit(Limit("query", 1, 60), "user@example.com")

    [record] = [r for r in caplog.records if r.getMessage() == "rate_limit_unavailable"]
    assert record.levelname == "WARNING"
    assert "user@example.com" not in str(record.__dict__)


def test_a_zero_limit_is_disabled() -> None:
    limiter = RateLimiter(MemoryCounterStore())

    for _ in range(100):
        limiter.hit(Limit("upload", 0, 60), "u")


def test_counter_keys_hold_no_personal_data() -> None:
    store = MemoryCounterStore()
    limiter = RateLimiter(store)

    limiter.hit(Limit("login-account", 5, 60), "someone@example.com")

    [key] = store._windows
    assert key.startswith("rl:login-account:")
    assert "someone" not in key
    assert "example" not in key


# --- client address -------------------------------------------------------------------------------

TRUSTED = [ip_network("172.16.0.0/12")]


@pytest.mark.parametrize(
    ("peer", "forwarded", "trusted", "expected"),
    [
        pytest.param("203.0.113.9", None, TRUSTED, "203.0.113.9", id="direct client"),
        pytest.param(
            "203.0.113.9",
            "198.51.100.1",
            TRUSTED,
            "203.0.113.9",
            id="untrusted peer: header ignored",
        ),
        pytest.param("172.18.0.5", "198.51.100.1", [], "172.18.0.5", id="no trusted proxies"),
        pytest.param(
            "172.18.0.5", "198.51.100.1", TRUSTED, "198.51.100.1", id="behind the trusted proxy"
        ),
        pytest.param(
            "172.18.0.5",
            "1.2.3.4, 198.51.100.1",
            TRUSTED,
            "198.51.100.1",
            id="a spoofed left-most entry is ignored",
        ),
        pytest.param(
            "172.18.0.5",
            "198.51.100.1, 172.20.0.2",
            TRUSTED,
            "198.51.100.1",
            id="chained trusted proxies",
        ),
        pytest.param(
            "172.18.0.5", "not-an-ip", TRUSTED, "172.18.0.5", id="garbage stops at the proxy"
        ),
        pytest.param(None, None, TRUSTED, "unknown", id="no peer"),
        pytest.param(
            "172.18.0.5", "172.20.0.2, 172.21.0.3", TRUSTED, "172.18.0.5", id="only proxies"
        ),
    ],
)
def test_client_address(
    peer: str | None, forwarded: str | None, trusted: list[Any], expected: str
) -> None:
    assert client_address(peer, forwarded, trusted) == expected


def test_trusted_proxies_are_validated() -> None:
    settings = make_settings(api_trusted_proxies="172.16.0.0/12, 10.0.0.1")
    assert [str(n) for n in settings.trusted_proxy_networks] == ["172.16.0.0/12", "10.0.0.1/32"]
    with pytest.raises(ValueError, match="API_TRUSTED_PROXIES"):
        make_settings(api_trusted_proxies="nginx")


# --- login throttle -------------------------------------------------------------------------------


def _throttle(clock: Clock, **overrides: int) -> LoginThrottle:
    settings = make_settings(
        login_max_failures_per_account_ip=overrides.get("account_ip", 3),
        login_max_failures_per_account=overrides.get("account", 5),
        login_max_failures_per_ip=overrides.get("ip", 8),
        login_failure_window_seconds=900,
    )
    return LoginThrottle(RateLimiter(MemoryCounterStore(clock)), settings)


def test_failures_from_one_address_block_that_address_for_that_account() -> None:
    clock = Clock()
    throttle = _throttle(clock)

    for _ in range(3):
        throttle.check("a@x.io", "10.0.0.1")
        throttle.failed("a@x.io", "10.0.0.1")
    with pytest.raises(TooManyLoginAttemptsError) as info:
        throttle.check("a@x.io", "10.0.0.1")

    assert (info.value.status_code, info.value.code) == (429, "TOO_MANY_LOGIN_ATTEMPTS")
    assert info.value.headers == {"Retry-After": "900"}
    throttle.check("a@x.io", "10.0.0.2")  # the owner elsewhere is not locked out
    throttle.check("b@x.io", "10.0.0.1")  # other accounts from this address are fine
    clock.now += 900
    throttle.check("a@x.io", "10.0.0.1")  # the window passed


def test_failures_spread_over_addresses_still_block_the_account() -> None:
    throttle = _throttle(Clock())

    for n in range(5):
        throttle.failed("a@x.io", f"10.0.0.{n}")

    with pytest.raises(TooManyLoginAttemptsError):
        throttle.check("a@x.io", "10.9.9.9")


def test_one_address_trying_many_accounts_is_blocked() -> None:
    throttle = _throttle(Clock())

    for n in range(8):
        throttle.failed(f"user{n}@x.io", "10.0.0.1")

    with pytest.raises(TooManyLoginAttemptsError):
        throttle.check("fresh@x.io", "10.0.0.1")


def test_a_successful_login_clears_the_account_and_address_counter() -> None:
    throttle = _throttle(Clock())
    for _ in range(2):
        throttle.failed("a@x.io", "10.0.0.1")

    throttle.succeeded("a@x.io", "10.0.0.1")
    for _ in range(2):
        throttle.failed("a@x.io", "10.0.0.1")

    throttle.check("a@x.io", "10.0.0.1")  # 2 failures since the success, limit 3


# --- per-user daily LLM limit ---------------------------------------------------------------

USER = uuid.UUID("44444444-4444-4444-4444-444444444444")
OTHER = uuid.UUID("55555555-5555-5555-5555-555555555555")
REQUEST = StructuredRequest(
    task="route",
    system="s",
    user="u",
    schema_name="route",
    json_schema={},
    max_output_tokens=256,
    prompt_version="router-v2",
)


class PaidProvider(FakeLLMProvider):
    """A scripted provider that presents itself as a real (billable) one."""

    @property
    def name(self) -> str:
        return "paid"


def _paid() -> PaidProvider:
    return PaidProvider(script={"route": [{"intent": "analysis", "reason": "r"}]})


def test_calls_are_counted_per_user_and_refused_over_the_daily_limit() -> None:
    limiter = LLMUsageLimiter(MemoryCounterStore(), 2, today=lambda: dt.date(2026, 9, 28))
    inner = _paid()
    provider = limit_usage(inner, limiter, USER)

    provider.complete(REQUEST)
    provider.complete(REQUEST)
    with pytest.raises(LLMUsageLimitError) as info:
        provider.complete(REQUEST)

    assert (info.value.status_code, info.value.code) == (429, "LLM_USAGE_LIMIT_EXCEEDED")
    assert len(inner.requests) == 2  # the refused call never reached the provider
    assert limiter.used(USER) == 3
    assert limiter.used(OTHER) == 0
    with pytest.raises(LLMUsageLimitError):
        limiter.check(USER)
    limiter.check(OTHER)
    limit_usage(_paid(), limiter, OTHER).complete(REQUEST)


def test_the_limit_resets_each_utc_day() -> None:
    day = [dt.date(2026, 9, 28)]
    limiter = LLMUsageLimiter(MemoryCounterStore(), 1, today=lambda: day[0])
    provider = limit_usage(_paid(), limiter, USER)
    provider.complete(REQUEST)
    with pytest.raises(LLMUsageLimitError):
        provider.complete(REQUEST)

    day[0] = dt.date(2026, 9, 29)

    provider.complete(REQUEST)


def test_the_fake_provider_and_a_zero_limit_are_never_counted() -> None:
    limiter = LLMUsageLimiter(MemoryCounterStore(), 1)
    fake = FakeLLMProvider(script={"route": [{"intent": "analysis", "reason": "r"}]})

    assert limit_usage(fake, limiter, USER) is fake
    for _ in range(3):
        limit_usage(fake, limiter, USER).complete(REQUEST)
    assert limiter.used(USER) == 0
    unlimited = LLMUsageLimiter(MemoryCounterStore(), 0)
    paid = _paid()
    assert limit_usage(paid, unlimited, USER) is paid
    assert limit_usage(paid, None, USER) is paid
    unlimited.check(USER)


def test_the_wrapper_keeps_the_provider_identity() -> None:
    provider = limit_usage(_paid(), LLMUsageLimiter(MemoryCounterStore(), 5), USER)

    assert isinstance(provider, UsageLimitedProvider)
    assert (provider.name, provider.model) == ("paid", "fake-model")


def test_an_unreachable_store_refuses_the_call() -> None:
    limiter = LLMUsageLimiter(BrokenStore(), 5)
    inner = _paid()

    with pytest.raises(LLMUsageUnavailableError) as info:
        limit_usage(inner, limiter, USER).complete(REQUEST)
    with pytest.raises(LLMUsageUnavailableError):
        limiter.check(USER)

    assert info.value.code == "LLM_USAGE_UNAVAILABLE"
    assert inner.requests == []  # fail closed: this limit protects money


def test_the_limit_applies_only_when_a_real_provider_answers_workflows() -> None:
    real = {"llm_provider": "anthropic", "llm_model": "m", "llm_api_key": "k"}

    assert make_settings(**real).llm_usage_limited
    assert not make_settings().llm_usage_limited  # fake provider
    assert not make_settings(**real, llm_daily_call_limit_per_user=0).llm_usage_limited
    assert not make_settings(**real, agent_planner="deterministic").llm_usage_limited


def test_a_disabled_limit_counts_nothing() -> None:
    store = MemoryCounterStore()
    limiter = LLMUsageLimiter(store, 0)

    limiter.consume(USER)

    assert store.get(f"llm-calls:{USER}:{dt.datetime.now(dt.UTC).date().isoformat()}") == (0, 0)
