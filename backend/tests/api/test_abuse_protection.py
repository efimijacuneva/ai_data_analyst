"""Abuse protection over HTTP: login throttling, rate limits, quotas, bounded list offsets,
security headers, and the per-user daily LLM limit (fake providers only, no Redis)."""

import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agents.demo import demo_responder
from app.core import counters as counters_module
from app.core.config import Settings
from app.core.counters import CounterStore, CounterStoreError, MemoryCounterStore
from app.db.database import Database
from app.llm.providers.fake import FakeLLMProvider
from app.main import create_app
from app.services.llm_usage import LLMUsageLimiter, LLMUsageLimitError
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.factories import PASSWORD, register_and_login, upload
from tests.job_fakes import InlineJobQueue, RecordingJobQueue, ask, failed, submit_job, succeeded

pytestmark = pytest.mark.integration

LOGIN = "/api/v1/auth/login"
REGISTER = "/api/v1/auth/register"
CSV = b"region,revenue\nNorth,10.5\nSouth,20.0\nEast,7.25\n"
REAL_PROVIDER = {"llm_provider": "anthropic", "llm_model": "some-model", "llm_api_key": "k"}


class PaidProvider(FakeLLMProvider):
    """The offline demo model, presenting itself as a real (billable) provider."""

    @property
    def name(self) -> str:
        return "paid"


@pytest.fixture
def make_client(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> Iterator[Any]:
    clients: list[TestClient] = []

    def _make(
        *,
        queue: Any = None,
        counters: CounterStore | None = None,
        peer: str = "testclient",
        **overrides: Any,
    ) -> TestClient:
        settings = db_settings.model_copy(update=overrides)
        app = create_app(
            settings, database, storage, job_queue=queue or RecordingJobQueue(), counters=counters
        )
        client = TestClient(app, client=(peer, 50000))
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def _login(client: TestClient, email: str, password: str, **headers: str) -> Any:
    return client.post(LOGIN, json={"email": email, "password": password}, headers=headers)


def _dataset(client: TestClient, headers: dict[str, str]) -> str:
    response = upload(client, headers, CSV, filename="regions.csv")
    assert response.status_code == 201, response.text
    return str(response.json()["dataset"]["id"])


# --- login ---------------------------------------------------------------------------------------


def test_repeated_failed_logins_are_throttled(make_client: Any) -> None:
    client = make_client()
    register_and_login(client, "victim@example.com")
    register_and_login(client, "other@example.com")

    for _ in range(5):
        assert _login(client, "victim@example.com", "wrong-password-123").status_code == 401
    blocked = _login(client, "victim@example.com", PASSWORD)  # even the right password

    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "TOO_MANY_LOGIN_ATTEMPTS"
    assert error["message"] == "Too many failed login attempts. Try again later."
    assert 0 < int(blocked.headers["Retry-After"]) <= 900
    assert error["details"] == {"retry_after_seconds": int(blocked.headers["Retry-After"])}
    # Another account from the same client is not affected.
    assert _login(client, "other@example.com", PASSWORD).status_code == 200


class _UnreachableRedis:
    """The shared counter store's host is gone: every call blocks until the test ends."""

    def __init__(self) -> None:
        self.calls = 0
        self.release = threading.Event()

    def _hang(self) -> None:
        self.calls += 1
        self.release.wait(30)
        raise CounterStoreError("TimeoutError")

    def increment(self, key: str, window_seconds: int) -> int:
        self._hang()
        return 0  # pragma: no cover

    def get(self, key: str) -> tuple[int, int]:
        self._hang()
        return 0, 0  # pragma: no cover

    def reset(self, key: str) -> None:
        self._hang()


def test_logins_stay_fast_and_throttled_while_redis_hangs(
    make_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(counters_module, "BREAKER_SECONDS", 120)  # no re-check in this test
    redis_down = _UnreachableRedis()
    client = make_client(counters=redis_down)
    try:
        register_and_login(client, "victim@example.com")  # its rate limit meets the outage
        failures = []
        for _ in range(5):
            started = time.monotonic()
            assert _login(client, "victim@example.com", "wrong-password-123").status_code == 401
            failures.append(time.monotonic() - started)
        started = time.monotonic()
        blocked = _login(client, "victim@example.com", PASSWORD)
        blocked_after = time.monotonic() - started
    finally:
        redis_down.release.set()

    # Counted in the process during the outage: the throttle still holds.
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "TOO_MANY_LOGIN_ATTEMPTS"
    assert blocked_after < 0.2  # no password hash, and no wait for Redis
    assert max(failures) < 1.0  # the password hash only: Redis is not waited for again
    assert redis_down.calls == 1  # one call waited its 0.25 s; the breaker kept the rest away


def test_unknown_accounts_are_throttled_identically(make_client: Any) -> None:
    client = make_client()

    for _ in range(5):
        assert _login(client, "nobody@example.com", "wrong-password-123").status_code == 401
    blocked = _login(client, "nobody@example.com", "wrong-password-123")

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "TOO_MANY_LOGIN_ATTEMPTS"


def test_legitimate_logins_keep_working(make_client: Any) -> None:
    client = make_client()
    register_and_login(client, "forgetful@example.com")

    for _ in range(3):
        for _ in range(4):  # below the limit of 5 ...
            assert _login(client, "forgetful@example.com", "typo-password-1").status_code == 401
        # ... and each success clears the account-and-address counter.
        assert _login(client, "forgetful@example.com", PASSWORD).status_code == 200


def test_email_case_does_not_bypass_the_throttle(make_client: Any) -> None:
    client = make_client()
    register_and_login(client, "case@example.com")

    for variant in (
        "Case@example.com",
        "CASE@example.com",
        " case@EXAMPLE.com",
        "case@example.com",
    ):
        _login(client, variant, "wrong-password-123")
    _login(client, "cAse@example.com", "wrong-password-123")

    assert _login(client, "case@example.com", PASSWORD).status_code == 429


def test_forwarded_addresses_count_only_behind_a_trusted_proxy(make_client: Any) -> None:
    behind_proxy = make_client(peer="172.18.0.5", api_trusted_proxies=["172.16.0.0/12"])
    register_and_login(behind_proxy, "proxied@example.com")

    for _ in range(5):
        _login(
            behind_proxy,
            "proxied@example.com",
            "wrong-password-123",
            **{"X-Forwarded-For": "198.51.100.1"},
        )

    assert (
        _login(
            behind_proxy, "proxied@example.com", PASSWORD, **{"X-Forwarded-For": "198.51.100.1"}
        ).status_code
        == 429
    )
    assert (
        _login(
            behind_proxy,
            "proxied@example.com",
            PASSWORD,
            **{
                "X-Forwarded-For": "198.51.100.2"  # the owner, from elsewhere
            },
        ).status_code
        == 200
    )


def test_a_spoofed_forwarded_header_does_not_evade_the_throttle(make_client: Any) -> None:
    client = make_client(peer="203.0.113.7")  # no trusted proxies: headers are ignored
    register_and_login(client, "spoof@example.com")

    for n in range(5):
        _login(
            client,
            "spoof@example.com",
            "wrong-password-123",
            **{"X-Forwarded-For": f"198.51.100.{n}"},
        )

    assert (
        _login(
            client, "spoof@example.com", PASSWORD, **{"X-Forwarded-For": "198.51.100.99"}
        ).status_code
        == 429
    )


def test_registration_is_rate_limited_per_address(make_client: Any) -> None:
    client = make_client(register_max_per_ip_per_hour=2)

    for n in range(2):
        body = {"email": f"new{n}@example.com", "password": PASSWORD}
        assert client.post(REGISTER, json=body).status_code == 201
    blocked = client.post(REGISTER, json={"email": "new9@example.com", "password": PASSWORD})

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert "Retry-After" in blocked.headers


# --- per-user request budgets and quotas ---------------------------------------------------------


def test_uploads_are_rate_limited_per_user(make_client: Any) -> None:
    client = make_client(upload_max_per_user_per_hour=2)
    alice = register_and_login(client, "alice@example.com")
    bob = register_and_login(client, "bob@example.com")

    _dataset(client, alice)
    _dataset(client, alice)
    blocked = upload(client, alice, CSV, filename="regions.csv")

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert int(blocked.headers["Retry-After"]) > 0
    _dataset(client, bob)  # budgets are per user


def test_rate_limits_come_after_authentication(make_client: Any) -> None:
    client = make_client(upload_max_per_user_per_hour=1)

    for _ in range(3):
        response = client.post("/api/v1/datasets/upload", files={"file": ("a.csv", CSV)})
        assert response.status_code == 401  # never 429 for an anonymous request


def test_job_submissions_are_rate_limited(make_client: Any) -> None:
    client = make_client(job_submit_max_per_user_per_minute=2, job_max_active_per_user=0)
    headers = register_and_login(client, "busy@example.com")
    dataset = _dataset(client, headers)

    for _ in range(2):
        assert submit_job(client, headers, dataset, "total revenue by region").status_code == 202
    blocked = submit_job(client, headers, dataset, "total revenue by region")

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"


def test_unfinished_jobs_are_capped_per_user(make_client: Any) -> None:
    queue = RecordingJobQueue()  # jobs stay queued
    client = make_client(queue=queue, job_max_active_per_user=2)
    headers = register_and_login(client, "patient@example.com")
    dataset = _dataset(client, headers)
    first = submit_job(client, headers, dataset, "q").json()["id"]
    assert submit_job(client, headers, dataset, "q").status_code == 202

    blocked = submit_job(client, headers, dataset, "q")

    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "TOO_MANY_ACTIVE_JOBS"
    assert error["details"] == {"max_active_jobs": 2}
    assert len(queue.sent) == 2  # nothing was stored or queued for the refused request
    client.post(f"/api/v1/jobs/{first}/cancel", headers=headers)
    assert submit_job(client, headers, dataset, "q").status_code == 202


def test_dataset_and_version_quotas(make_client: Any) -> None:
    client = make_client(dataset_max_per_user=1, dataset_max_versions=2)
    headers = register_and_login(client, "hoarder@example.com")
    dataset = _dataset(client, headers)

    second = upload(client, headers, CSV, filename="regions.csv")
    version_2 = upload(client, headers, CSV, filename="regions.csv", data={"dataset_id": dataset})
    version_3 = upload(client, headers, CSV, filename="regions.csv", data={"dataset_id": dataset})

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "DATASET_QUOTA_REACHED"
    assert second.json()["error"]["details"] == {"max_datasets": 1}
    assert version_2.status_code == 201
    assert version_3.status_code == 409
    assert version_3.json()["error"]["code"] == "DATASET_VERSION_QUOTA_REACHED"
    assert client.delete(f"/api/v1/datasets/{dataset}", headers=headers).status_code == 204
    _dataset(client, headers)  # deleting frees the quota


@pytest.mark.parametrize("path", ["/api/v1/datasets", "/api/v1/jobs", "/api/v1/models"])
def test_list_offsets_are_bounded(make_client: Any, path: str) -> None:
    """Regression: an offset past 2^63 overflowed PostgreSQL's bigint and answered 500."""
    client = make_client()
    headers = register_and_login(client, "pager@example.com")

    huge = client.get(path, params={"offset": 10**20}, headers=headers)
    edge = client.get(path, params={"offset": 1_000_000}, headers=headers)

    assert huge.status_code == 422
    assert huge.json()["error"]["code"] == "VALIDATION_ERROR"
    assert edge.status_code == 200
    assert edge.json()["items"] == []


# --- security headers ----------------------------------------------------------------------------


def test_api_responses_are_never_cached(make_client: Any) -> None:
    """Regression: the login response (a bearer token) and private data had no Cache-Control,
    so a browser or proxy could store them (RFC 6749 section 5.1 requires no-store)."""
    client = make_client()
    register_and_login(client, "cache@example.com")

    for response in (
        _login(client, "cache@example.com", PASSWORD),
        client.get("/api/v1/datasets"),  # an error response too (401)
    ):
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Pragma"] == "no-cache"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    health = client.get("/health")
    assert health.headers["X-Content-Type-Options"] == "nosniff"
    assert "no-store" not in health.headers.get("Cache-Control", "")


# --- per-user daily LLM limit --------------------------------------------------------------------


def _user_id(client: TestClient, headers: dict[str, str]) -> uuid.UUID:
    return uuid.UUID(client.get("/api/v1/auth/me", headers=headers).json()["id"])


def test_an_account_at_its_daily_llm_limit_cannot_submit(make_client: Any) -> None:
    counters = MemoryCounterStore()
    queue = RecordingJobQueue()
    client = make_client(
        queue=queue, counters=counters, llm_daily_call_limit_per_user=2, **REAL_PROVIDER
    )
    headers = register_and_login(client, "spender@example.com")
    dataset = _dataset(client, headers)
    limiter = LLMUsageLimiter(counters, 2)
    user = _user_id(client, headers)
    limiter.consume(user)
    assert submit_job(client, headers, dataset, "q").status_code == 202  # 1 of 2 used
    limiter.consume(user)

    blocked = submit_job(client, headers, dataset, "q")

    assert blocked.status_code == 429
    assert blocked.json()["error"] == {
        "code": "LLM_USAGE_LIMIT_EXCEEDED",
        "message": (
            "This account has reached its daily limit of language model requests. "
            "Try again tomorrow (UTC)."
        ),
        "request_id": blocked.headers["X-Request-ID"],
        "details": None,
    }
    assert len(queue.sent) == 1  # the refused job was never stored or queued
    assert client.get("/api/v1/jobs", headers=headers).json()["total"] == 1


def test_the_fake_provider_is_not_limited(make_client: Any) -> None:
    counters = MemoryCounterStore()
    client = make_client(counters=counters, llm_daily_call_limit_per_user=1)  # LLM_PROVIDER=fake
    headers = register_and_login(client, "free@example.com")
    dataset = _dataset(client, headers)
    user = _user_id(client, headers)
    for _ in range(3):
        LLMUsageLimiter(counters, 100).consume(user)  # same counter; limit 1 is exceeded

    assert submit_job(client, headers, dataset, "q").status_code == 202


def _worker_client(
    make_client: Any,
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    *,
    daily_limit: int,
    llm_usage: LLMUsageLimiter | None = None,
) -> tuple[TestClient, PaidProvider]:
    provider = PaidProvider(responder=demo_responder)
    settings = db_settings.model_copy(
        update={"llm_daily_call_limit_per_user": daily_limit, "celery_task_max_retries": 2}
    )
    runner = JobRunner(
        database=database,
        storage=storage,
        settings=settings,
        provider=provider,
        llm_usage=llm_usage or LLMUsageLimiter(MemoryCounterStore(), daily_limit),
    )
    queue = InlineJobQueue(runner, max_retries=2)
    return make_client(queue=queue, llm_daily_call_limit_per_user=daily_limit), provider


def test_the_worker_refuses_real_calls_over_the_daily_limit(
    make_client: Any,
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    sample_data_dir: Any,
) -> None:
    client, provider = _worker_client(make_client, db_settings, database, storage, daily_limit=1)
    headers = register_and_login(client, "worker-limit@example.com")
    sales = upload(client, headers, (sample_data_dir / "sales.csv").read_bytes())
    dataset = sales.json()["dataset"]["id"]

    body = ask(client, headers, dataset, "total revenue by category")

    failure = failed(body)
    assert failure["code"] == "LLM_USAGE_LIMIT_EXCEEDED"
    assert [(c["task"], c["error_code"]) for c in failure["llm_calls"]] == [
        ("route", None),
        ("plan", "LLM_USAGE_LIMIT_EXCEEDED"),
    ]
    assert [r.task for r in provider.requests] == ["route"]  # the refused call was never made
    assert body["job"]["retry_count"] == 0  # a limit is not a transient failure


def test_a_routing_call_over_the_daily_limit_reports_the_limit(
    make_client: Any,
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    sample_data_dir: Any,
) -> None:
    """The limit can be reached between submission and the routing call (another job of the
    same account): the job fails with the limit's code, not as a question that could not be
    classified, and is not retried."""
    worker_usage = LLMUsageLimiter(MemoryCounterStore(), 1)
    client, provider = _worker_client(
        make_client, db_settings, database, storage, daily_limit=1, llm_usage=worker_usage
    )
    headers = register_and_login(client, "route-limit@example.com")
    sales = upload(client, headers, (sample_data_dir / "sales.csv").read_bytes())
    worker_usage.consume(_user_id(client, headers))  # the account's one call is spent

    body = ask(client, headers, sales.json()["dataset"]["id"], "total revenue by category")

    failure = failed(body)
    assert failure["code"] == "LLM_USAGE_LIMIT_EXCEEDED"
    assert failure["message"] == LLMUsageLimitError.message
    assert [(c["task"], c["error_code"]) for c in failure["llm_calls"]] == [
        ("route", "LLM_USAGE_LIMIT_EXCEEDED")
    ]
    assert provider.requests == []  # the refused call was never made
    assert body["job"]["retry_count"] == 0  # a limit is not a transient failure


def test_a_summary_over_the_limit_falls_back_to_facts(
    make_client: Any,
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    sample_data_dir: Any,
) -> None:
    client, provider = _worker_client(make_client, db_settings, database, storage, daily_limit=2)
    headers = register_and_login(client, "summary-limit@example.com")
    sales = upload(client, headers, (sample_data_dir / "sales.csv").read_bytes())

    result = succeeded(
        ask(client, headers, sales.json()["dataset"]["id"], "total revenue by category")
    )

    assert result["report_data"]["narrative"]["source"] == "fact_only"
    assert (
        "This account's daily limit of language model requests was reached; "
        "a fact-only summary is shown instead."
    ) in result["warnings"]
    assert [r.task for r in provider.requests] == ["route", "plan"]
