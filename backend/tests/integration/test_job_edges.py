"""Defensive paths of the job lifecycle: races between the worker, the user and
reconciliation, and storage or database outages at the worst moment."""

import logging
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agents.demo import demo_responder
from app.core.config import Settings
from app.db.database import Database
from app.db.models.dataset import Dataset
from app.db.models.job import JobStatus, JobType
from app.db.repositories.jobs import JobRepository
from app.llm.base import StructuredRequest
from app.llm.errors import LLMUnavailableError
from app.llm.providers.fake import FakeLLMProvider, FakeReply
from app.main import create_app
from app.services.jobs import JobReconciler, remove_object
from app.services.storage import keys
from app.workers.celery_app import build_celery_app
from app.workers.queue import CeleryJobQueue
from app.workers.runner import DONE, JobRunner
from app.workers.worker import create_worker
from tests.conftest import UNREACHABLE_DATABASE_URL, make_settings
from tests.factories import register_and_login, upload
from tests.job_fakes import MemoryStorage, RecordingJobQueue, job_row, submit_job

pytestmark = pytest.mark.integration

SALES = b"order_id,region,revenue\n1,North,10.5\n2,South,20.0\n3,North,5.0\n"


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def env(db_settings: Settings, database: Database, storage: MemoryStorage) -> Iterator[Any]:
    """(client, headers, dataset id) with a recording queue."""
    app = create_app(db_settings, database, storage, job_queue=RecordingJobQueue())
    with TestClient(app) as client:
        headers = register_and_login(client, f"{uuid.uuid4().hex}@example.com")
        dataset = upload(client, headers, SALES, filename="sales.csv").json()["dataset"]["id"]
        yield client, headers, dataset


def submit(env: Any, question: str = "total revenue by category") -> uuid.UUID:
    client, headers, dataset = env
    response = submit_job(client, headers, dataset, question)
    assert response.status_code == 202, response.text
    return uuid.UUID(response.json()["id"])


class Hook:
    def __init__(self, task: str, action: Any, *, fail: bool = False) -> None:
        self.task, self.action, self.fail = task, action, fail

    def __call__(self, request: StructuredRequest) -> FakeReply:
        if request.task == self.task:
            self.action()
            if self.fail:
                return LLMUnavailableError()
        return demo_responder(request)


def test_a_cancel_request_during_a_retryable_failure_cancels_instead_of_retrying(
    env: Any, db_settings: Settings, database: Database, storage: MemoryStorage
) -> None:
    job_id = submit(env)
    client, headers, _ = env

    def cancel() -> None:
        assert client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers).status_code == 202

    fake = FakeLLMProvider(responder=Hook("route", cancel, fail=True))
    runner = JobRunner(database=database, storage=storage, settings=db_settings, provider=fake)

    assert runner.run(job_id, JobType.ANALYSIS, attempt=0) == DONE
    assert job_row(database, job_id)["status"] == "cancelled"


def test_failure_details_that_cannot_be_stored_still_fail_the_job(
    env: Any, db_settings: Settings, database: Database, storage: MemoryStorage
) -> None:
    job_id = submit(env, "which region should we expand into")
    runner = JobRunner(database=database, storage=storage, settings=db_settings)
    storage.fail.add("put")

    runner.run(job_id, JobType.ANALYSIS, attempt=0)

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["result_reference"]) == (
        "failed", "UNSUPPORTED_REQUEST", None,
    )  # fmt: skip


def test_a_failure_for_a_job_reconciliation_already_closed_is_discarded(
    env: Any, db_settings: Settings, database: Database, storage: MemoryStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    job_id = submit(env, "which region should we expand into")

    def reconciled() -> None:
        with database.session() as session:
            JobRepository(session).fail(
                job_id, sources={JobStatus.RUNNING}, code="JOB_TIMED_OUT", message="late"
            )
            session.commit()

    fake = FakeLLMProvider(responder=Hook("route", reconciled))
    runner = JobRunner(database=database, storage=storage, settings=db_settings, provider=fake)
    with caplog.at_level(logging.INFO):
        runner.run(job_id, JobType.ANALYSIS, attempt=0)

    assert job_row(database, job_id)["error_code"] == "JOB_TIMED_OUT"
    _, _, dataset = env
    assert not storage.exists(keys.job_result_key(uuid.UUID(dataset), job_id))
    assert "job_result_discarded" in caplog.text


def test_an_unreachable_database_reads_as_no_cancellation(
    db_settings: Settings, storage: MemoryStorage
) -> None:
    down = Database(UNREACHABLE_DATABASE_URL, connect_timeout_seconds=1)
    runner = JobRunner(database=down, storage=storage, settings=db_settings)

    assert runner._cancellation_requested(uuid.uuid4()) is False


def test_an_object_that_cannot_be_deleted_is_logged_as_orphaned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        remove_object(MemoryStorage(fail={"delete"}), "datasets/x/jobs/y/result.json")

    assert "orphaned_objects" in caplog.text


def test_reconciliation_rules_do_nothing_for_jobs_in_other_states(
    db_settings: Settings, database: Database
) -> None:
    with database.session() as session:
        repo = JobRepository(session)
        assert JobReconciler._time_out(repo, uuid.uuid4()) is False
        assert JobReconciler._expire(repo, uuid.uuid4()) is False


def test_an_explicit_version_is_pinned(env: Any) -> None:
    client, headers, dataset = env
    version = client.get(f"/api/v1/datasets/{dataset}", headers=headers).json()["latest_version"]

    response = submit_job(client, headers, dataset, "q", version_id=version["id"])

    assert response.json()["dataset_version_id"] == version["id"]


def test_a_dataset_without_versions_cannot_take_jobs(env: Any, database: Database) -> None:
    client, headers, _ = env
    owner = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    with database.session() as session:
        empty = Dataset(owner_id=uuid.UUID(owner), name="empty")
        session.add(empty)
        session.commit()

    response = submit_job(client, headers, str(empty.id), "q")

    assert (response.status_code, response.json()["error"]["code"]) == (
        404, "DATASET_VERSION_NOT_FOUND",
    )  # fmt: skip


def test_the_worker_shutdown_survives_a_failing_tracer(caplog: pytest.LogCaptureFixture) -> None:
    class Exploding:
        name = "exploding"

        def start_workflow(self, start: Any) -> Any:
            raise NotImplementedError

        def shutdown(self) -> None:
            raise ConnectionError("langfuse down")

    worker = create_worker(
        make_settings(), storage=MemoryStorage(), tracer=Exploding(), broker_url="memory://"
    )
    with caplog.at_level(logging.WARNING):
        worker.shutdown()

    assert "observability_error" in caplog.text


def test_the_api_builds_a_celery_queue_from_the_broker_url() -> None:
    application = create_app(make_settings(celery_broker_url="redis://redis:6379/0"))

    assert isinstance(application.state.job_queue, CeleryJobQueue)


def test_a_queue_without_a_broker_url_is_refused() -> None:
    with pytest.raises(ValueError, match="CELERY_BROKER_URL"):
        build_celery_app(make_settings())


def test_a_deleted_job_row_during_execution_is_handled(
    env: Any, db_settings: Settings, database: Database, storage: MemoryStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    job_id = submit(env)
    _, _, dataset = env

    def delete_dataset() -> None:  # the owner deletes the dataset while the job runs
        with database.engine.begin() as connection:
            connection.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": str(job_id)})

    fake = FakeLLMProvider(responder=Hook("route", delete_dataset))
    runner = JobRunner(database=database, storage=storage, settings=db_settings, provider=fake)
    with caplog.at_level(logging.INFO):
        assert runner.run(job_id, JobType.ANALYSIS, attempt=0) == DONE

    assert not storage.exists(keys.job_result_key(uuid.UUID(dataset), job_id))
    assert "job_result_discarded" in caplog.text
