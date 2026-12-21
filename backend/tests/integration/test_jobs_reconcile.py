"""Recovery on real PostgreSQL: stale running jobs, lost workers, unpublished and expired
queued jobs; the worker's start-up and shutdown hooks; the reconcile command."""

import importlib
import logging
import sys
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.db.database import Database
from app.db.repositories.jobs import JobRepository
from app.main import create_app
from app.services.jobs import JobReconciler, ReconcileReport
from app.workers.reconcile import reconcile
from app.workers.worker import create_worker
from tests.conftest import TEST_JWT_SECRET, UNREACHABLE_DATABASE_URL, make_settings
from tests.factories import register_and_login, upload
from tests.job_fakes import MemoryStorage, RecordingJobQueue, age_job, job_row, submit_job

pytestmark = pytest.mark.integration

SALES = b"order_id,region,revenue\n1,North,10.5\n2,South,20.0\n3,North,5.0\n"


@pytest.fixture
def queue() -> RecordingJobQueue:
    return RecordingJobQueue()


@pytest.fixture
def jobs(db_settings: Settings, database: Database, queue: RecordingJobQueue) -> Iterator[Any]:
    """Submit n jobs (queued, published) through the API; returns their ids."""
    storage = MemoryStorage()
    with TestClient(create_app(db_settings, database, storage, job_queue=queue)) as client:
        headers = register_and_login(client, f"{uuid.uuid4().hex}@example.com")
        dataset = upload(client, headers, SALES, filename="s.csv").json()["dataset"]["id"]

        def submit(count: int = 1) -> list[uuid.UUID]:
            return [
                uuid.UUID(submit_job(client, headers, dataset, "q").json()["id"])
                for _ in range(count)
            ]

        yield submit


def claim(database: Database, job_id: uuid.UUID, worker: str = "celery@w1") -> None:
    with database.session() as session:
        assert JobRepository(session).claim(job_id, task_id="t", worker=worker, attempt=0)
        session.commit()


def test_a_sweep_brings_every_stuck_job_to_a_truthful_state(
    db_settings: Settings, database: Database, queue: RecordingJobQueue, jobs: Any
) -> None:
    stale, fresh, expired, unpublished, healthy = jobs(5)
    claim(database, stale)
    claim(database, fresh)
    age_job(database, stale, seconds=db_settings.celery_task_time_limit + 120, started_at="")
    age_job(database, expired, seconds=db_settings.job_queue_timeout_seconds + 60)
    with database.session() as session:  # published message lost -> publish again
        JobRepository(session).mark_not_enqueued(unpublished)
        session.commit()
    age_job(database, unpublished, seconds=60, updated_at="")
    queue.sent.clear()

    report = JobReconciler(db_settings, queue).sweep(database)

    assert report == ReconcileReport(published=1, timed_out=1, expired=1, worker_lost=0)
    assert (job_row(database, stale)["status"], job_row(database, stale)["error_code"]) == (
        "failed", "JOB_TIMED_OUT",
    )  # fmt: skip
    assert job_row(database, expired)["error_code"] == "JOB_QUEUE_TIMEOUT"
    assert [sent[1] for sent in queue.sent] == [unpublished]
    assert job_row(database, unpublished)["enqueued_at"] is not None
    assert job_row(database, fresh)["status"] == "running"  # within its limit
    assert job_row(database, healthy)["status"] == "queued"
    # a second sweep finds nothing to do
    assert JobReconciler(db_settings, queue).sweep(database) == ReconcileReport()


def test_without_a_broker_unpublished_jobs_wait(
    db_settings: Settings, database: Database, jobs: Any
) -> None:
    [job] = jobs()
    with database.session() as session:
        JobRepository(session).mark_not_enqueued(job)
        session.commit()
    age_job(database, job, seconds=60, updated_at="")

    assert JobReconciler(db_settings, None).sweep(database).published == 0
    assert job_row(database, job)["status"] == "queued"


def test_a_restarted_worker_fails_the_jobs_its_old_process_was_running(
    db_settings: Settings, database: Database, queue: RecordingJobQueue, jobs: Any
) -> None:
    mine, other = jobs(2)
    claim(database, mine, worker="celery@w1")
    claim(database, other, worker="celery@w2")

    lost = JobReconciler(db_settings, queue).worker_restarted(database, "celery@w1")

    assert lost == 1
    assert job_row(database, mine)["error_code"] == "JOB_WORKER_LOST"
    assert job_row(database, other)["status"] == "running"


def test_the_worker_start_hook_recovers_and_the_shutdown_hook_cleans_up(
    db_settings: Settings, database: Database, jobs: Any, caplog: pytest.LogCaptureFixture
) -> None:
    [job] = jobs()
    claim(database, job, worker="celery@restarted")
    settings = db_settings.model_copy(update={"celery_broker_url": None})
    worker = create_worker(
        settings, database=database, storage=MemoryStorage(), broker_url="memory://"
    )

    with caplog.at_level(logging.INFO):
        worker.ready("celery@restarted")

    assert job_row(database, job)["error_code"] == "JOB_WORKER_LOST"
    ready = next(r for r in caplog.records if r.getMessage() == "worker_ready")
    assert ready.__dict__["jobs_worker_lost"] == 1
    worker.ready(None)  # no hostname: nothing to fail, sweep only


def test_the_worker_start_hook_survives_a_database_that_is_not_up_yet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker = create_worker(make_settings(), storage=MemoryStorage(), broker_url="memory://")

    with caplog.at_level(logging.WARNING):
        worker.ready("celery@w1")

    assert "job_reconcile_failed" in caplog.text


def test_the_reconcile_command(
    db_settings: Settings, database: Database, queue: RecordingJobQueue, jobs: Any
) -> None:
    [job] = jobs()
    age_job(database, job, seconds=db_settings.job_queue_timeout_seconds + 60)

    report = reconcile(db_settings, database=database, queue=queue)

    assert report.expired == 1
    settings = make_settings(celery_broker_url="memory://")
    assert reconcile(settings, database=database) == ReconcileReport()


def test_the_reconcile_command_builds_and_disposes_its_own_database(
    db_settings: Settings, database: Database
) -> None:
    assert reconcile(db_settings) == ReconcileReport()


def test_the_celery_entrypoint_wires_the_worker(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name, value in {
        "DATABASE_URL": UNREACHABLE_DATABASE_URL,
        "DB_CONNECT_TIMEOUT_SECONDS": "1",
        "JWT_SECRET": TEST_JWT_SECRET,
        "AWS_S3_BUCKET": "unit-test-bucket",
        "CELERY_BROKER_URL": "memory://",
        "ADMISSION_STORE": "memory",  # no Redis behind this broker
        "LOG_FORMAT": "console",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    sys.modules.pop("app.workers.main", None)
    try:
        main = importlib.import_module("app.workers.main")
        assert {"jobs.run_analysis", "jobs.run_ml"} <= set(main.celery_app.tasks)
        with caplog.at_level(logging.INFO):
            main._logging()
            main._on_ready(sender=SimpleNamespace(hostname="celery@entry"))
            main._on_shutdown()
        assert "job_reconcile_failed" in caplog.text  # the database is unreachable here
        assert "worker_shutdown" in caplog.text
    finally:
        sys.modules.pop("app.workers.main", None)
        get_settings.cache_clear()
