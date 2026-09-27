"""Celery layer: configuration, the exact message payload, task registration, and the task
wrapper's retry handling. Uses kombu's in-memory broker; no Redis needed."""

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from celery.exceptions import Retry

from app.db.models.job import JobType
from app.services.jobs import JobQueueUnavailableError, ReconcileReport
from app.workers.celery_app import QUEUES, TASK_NAMES, build_celery_app
from app.workers.queue import CeleryJobQueue, task_arguments
from app.workers.runner import DONE, JobInfrastructureError, RunDecision, retry_delay
from app.workers.tasks import WorkerRuntime, execute, parse_job_id, register_tasks
from tests.conftest import make_settings


def memory_app() -> Any:
    return build_celery_app(make_settings(), broker_url="memory://")


def drain(app: Any, queue: str) -> list[Any]:
    messages = []
    with app.connection_for_read() as connection:
        simple = connection.SimpleQueue(queue)
        while True:
            try:
                message = simple.get(timeout=0.2)
            except simple.Empty:
                break
            message.ack()
            messages.append(message)
        simple.close()
    return messages


# --- configuration --------------------------------------------------------------------------------


def test_celery_is_configured_for_safe_delivery() -> None:
    settings = make_settings()
    conf = memory_app().conf

    assert conf.task_serializer == "json"
    assert conf.accept_content == ["json"]  # never pickle
    assert conf.result_accept_content == ["json"]
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.task_ignore_result is True
    assert conf.result_backend is None  # job state lives in PostgreSQL
    assert conf.worker_pool == "threads"
    assert conf.worker_concurrency == settings.celery_worker_concurrency
    assert conf.timezone == "UTC"
    assert conf.enable_utc is True
    assert conf.task_create_missing_queues is False
    assert conf.broker_transport_options["visibility_timeout"] > settings.celery_task_time_limit
    assert {(q.name, q.exchange.name, q.routing_key) for q in conf.task_queues} == {
        ("analysis", "analysis", "analysis"),
        ("ml", "ml", "ml"),
    }
    assert conf.task_routes == {
        "jobs.run_analysis": {"queue": "analysis"},
        "jobs.run_ml": {"queue": "ml"},
    }


def test_the_broker_url_is_required() -> None:
    with pytest.raises(ValueError, match="CELERY_BROKER_URL"):
        build_celery_app(make_settings())


def test_the_configured_broker_url_is_used() -> None:
    settings = make_settings(celery_broker_url="redis://redis:6379/0")

    assert build_celery_app(settings).conf.broker_url == "redis://redis:6379/0"


def test_job_types_map_to_fixed_tasks_and_queues() -> None:
    assert set(TASK_NAMES) == set(JobType) == set(QUEUES)
    assert TASK_NAMES == {JobType.ANALYSIS: "jobs.run_analysis", JobType.ML: "jobs.run_ml"}


# --- the message on the wire ----------------------------------------------------------------------


@pytest.mark.parametrize("job_type", list(JobType))
def test_a_published_message_carries_only_the_job_id(job_type: JobType) -> None:
    app = memory_app()
    job_id = uuid.uuid4()

    task_id = CeleryJobQueue(app).enqueue(job_type, job_id)

    [message] = drain(app, QUEUES[job_type])
    others = [queue for other, queue in QUEUES.items() if other is not job_type]
    assert all(drain(app, queue) == [] for queue in others)  # delivered to one queue only
    assert message.headers["task"] == TASK_NAMES[job_type]
    assert message.headers["id"] == task_id
    assert message.content_type == "application/json"
    args, kwargs, _embed = json.loads(message.body)
    assert args == [str(job_id)] == task_arguments(job_id)
    assert kwargs == {}
    assert len(message.body) < 512  # identifiers only, never data


def test_publishing_to_an_unreachable_broker_fails_fast_and_quietly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = build_celery_app(make_settings(), broker_url="redis://:broker-password@127.0.0.1:1/0")
    started = time.perf_counter()

    with caplog.at_level(logging.DEBUG), pytest.raises(JobQueueUnavailableError):
        CeleryJobQueue(app).enqueue(JobType.ANALYSIS, uuid.uuid4())

    assert time.perf_counter() - started < 30
    assert "broker-password" not in caplog.text
    assert "job_queue_publish_failed" in caplog.text


# --- the task wrapper -----------------------------------------------------------------------------


@dataclass
class FakeRunner:
    decisions: list[RunDecision | Exception] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    lost: list[uuid.UUID] = field(default_factory=list)

    def run(self, job_id: uuid.UUID, job_type: JobType, **kwargs: Any) -> RunDecision:
        self.calls.append({"job_id": job_id, "job_type": job_type, **kwargs})
        decision = self.decisions.pop(0) if self.decisions else DONE
        if isinstance(decision, Exception):
            raise decision
        return decision

    def message_lost(self, job_id: uuid.UUID) -> None:
        self.lost.append(job_id)


@dataclass
class FakeReconciler:
    fail: bool = False
    sweeps: int = 0

    def sweep(self, database: Any) -> ReconcileReport:
        self.sweeps += 1
        if self.fail:
            raise ConnectionError("db down")
        return ReconcileReport()


class FakeTask:
    def __init__(self, retries: int = 0, fail_publish: bool = False) -> None:
        self.request = SimpleNamespace(retries=retries, id="task-1", hostname="celery@w1")
        self.fail_publish = fail_publish
        self.published: list[tuple[float, int | None]] = []

    def retry(self, *, countdown: float, max_retries: int | None, throw: bool) -> Retry:
        assert throw is False
        if self.fail_publish:
            raise ConnectionError("broker down")
        self.published.append((countdown, max_retries))
        return Retry("retry")


def runtime(runner: FakeRunner, reconciler: FakeReconciler | None = None) -> WorkerRuntime:
    return WorkerRuntime(
        runner=runner,  # type: ignore[arg-type]
        reconciler=reconciler or FakeReconciler(),  # type: ignore[arg-type]
        database=None,  # type: ignore[arg-type]
        max_retries=2,
    )


def test_a_task_runs_the_job_with_its_delivery_metadata() -> None:
    runner, reconciler = FakeRunner(), FakeReconciler()
    job_id = uuid.uuid4()

    execute(FakeTask(retries=1), runtime(runner, reconciler), JobType.ML, str(job_id))  # type: ignore[arg-type]

    assert runner.calls == [
        {"job_id": job_id, "job_type": JobType.ML, "attempt": 1, "task_id": "task-1",
         "worker": "celery@w1"},
    ]  # fmt: skip
    assert reconciler.sweeps == 1  # opportunistic recovery after each job


@pytest.mark.parametrize("payload", [None, 42, "", "not-a-uuid", "../../etc", {"id": "x"}])
def test_malformed_payloads_are_rejected_without_running_anything(
    payload: object, caplog: pytest.LogCaptureFixture
) -> None:
    runner = FakeRunner()

    execute(FakeTask(), runtime(runner), JobType.ANALYSIS, payload)  # type: ignore[arg-type]

    assert runner.calls == []
    assert "job_payload_rejected" in caplog.text
    assert parse_job_id(payload) is None


def test_the_runner_asking_for_a_retry_publishes_one() -> None:
    runner = FakeRunner(decisions=[RunDecision(retry_in=20.0)])
    task = FakeTask()

    with pytest.raises(Retry):
        execute(task, runtime(runner), JobType.ANALYSIS, str(uuid.uuid4()))  # type: ignore[arg-type]

    assert task.published == [(20.0, 2)]


def test_an_infrastructure_error_before_the_claim_is_retried_with_backoff() -> None:
    runner = FakeRunner(decisions=[JobInfrastructureError()])
    task = FakeTask(retries=1)

    with pytest.raises(Retry):
        execute(task, runtime(runner), JobType.ANALYSIS, str(uuid.uuid4()))  # type: ignore[arg-type]

    assert task.published == [(retry_delay(1), 2)]


def test_infrastructure_retries_are_bounded(caplog: pytest.LogCaptureFixture) -> None:
    runner = FakeRunner(decisions=[JobInfrastructureError()])
    task = FakeTask(retries=2)

    execute(task, runtime(runner), JobType.ANALYSIS, str(uuid.uuid4()))  # type: ignore[arg-type]

    assert task.published == []
    assert "job_retries_exhausted" in caplog.text


def test_a_retry_that_cannot_be_published_hands_the_job_to_reconciliation() -> None:
    runner = FakeRunner(decisions=[RunDecision(retry_in=10.0)])
    job_id = uuid.uuid4()

    execute(FakeTask(fail_publish=True), runtime(runner), JobType.ANALYSIS, str(job_id))  # type: ignore[arg-type]

    assert runner.lost == [job_id]


def test_a_failing_reconciliation_never_fails_the_task(caplog: pytest.LogCaptureFixture) -> None:
    reconciler = FakeReconciler(fail=True)

    execute(FakeTask(), runtime(FakeRunner(), reconciler), JobType.ANALYSIS, str(uuid.uuid4()))  # type: ignore[arg-type]

    assert "job_reconcile_failed" in caplog.text


def test_retry_backoff_is_exponential_and_capped() -> None:
    assert [retry_delay(n) for n in range(7)] == [10, 20, 40, 80, 160, 300, 300]


# --- registration ---------------------------------------------------------------------------------


def test_exactly_the_two_job_tasks_are_registered() -> None:
    app = memory_app()
    tasks = register_tasks(app, runtime(FakeRunner()))

    ours = {name for name in app.tasks if not name.startswith("celery.")}
    assert ours == set(TASK_NAMES.values())
    assert {job_type: task.name for job_type, task in tasks.items()} == TASK_NAMES
    for task in tasks.values():
        assert task.acks_late is True
        assert task.max_retries == 2
        assert task.ignore_result is True


@pytest.mark.parametrize("job_type", list(JobType))
def test_each_registered_task_hands_its_own_job_type_to_the_runner(job_type: JobType) -> None:
    app = memory_app()
    runner = FakeRunner()
    tasks = register_tasks(app, runtime(runner))
    job_id = uuid.uuid4()

    tasks[job_type](str(job_id))

    [call] = runner.calls
    assert (call["job_id"], call["job_type"], call["attempt"]) == (job_id, job_type, 0)


def test_an_unknown_task_name_is_not_executable() -> None:
    app = memory_app()
    register_tasks(app, runtime(FakeRunner()))

    with pytest.raises(KeyError):
        app.tasks["os.system"]


def test_an_infrastructure_retry_that_cannot_be_published_is_handed_over() -> None:
    runner = FakeRunner(decisions=[JobInfrastructureError()])
    job_id = uuid.uuid4()
    task = FakeTask(fail_publish=True)

    execute(task, runtime(runner), JobType.ANALYSIS, str(job_id))  # type: ignore[arg-type]

    assert runner.lost == [job_id]
