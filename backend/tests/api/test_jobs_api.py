"""The jobs API over HTTP: submission (fast, nothing runs in the request), owner scoping,
listing, cancellation, results, enqueue failures and read-time recovery."""

import logging
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.database import Database
from app.db.models.job import JobType
from app.main import create_app
from app.services.analysis.service import AnalysisEngine
from app.services.storage import keys
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.factories import PASSWORD, register_and_login, upload
from tests.job_fakes import (
    JOBS,
    MemoryStorage,
    RecordingJobQueue,
    age_job,
    job_row,
    run_like_the_worker,
    submit_job,
)
from tests.ml_fakes import FakeTracker

pytestmark = pytest.mark.integration


@pytest.fixture
def queue() -> RecordingJobQueue:
    return RecordingJobQueue()


@pytest.fixture
def client(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, queue: RecordingJobQueue
) -> Iterator[TestClient]:
    app = create_app(db_settings, database, storage, ml_tracker=FakeTracker(), job_queue=queue)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def owner(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "jobs-owner@example.com")


@pytest.fixture
def intruder(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "jobs-intruder@example.com")


@pytest.fixture
def sales(client: TestClient, owner: dict[str, str], sample_data_dir: Path) -> str:
    response = upload(
        client, owner, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
    )
    return str(response.json()["dataset"]["id"])


def submitted(client: TestClient, owner: dict[str, str], dataset: str, **kw: Any) -> dict[str, Any]:
    response = submit_job(
        client, owner, dataset, kw.pop("question", "total revenue by category"), **kw
    )
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


def run(
    settings: Settings, database: Database, storage: S3ObjectStorage, job: dict[str, Any]
) -> None:
    runner = JobRunner(database=database, storage=storage, settings=settings)
    run_like_the_worker(runner, JobType(job["job_type"]), uuid.UUID(job["id"]))


# --- submission -----------------------------------------------------------------------------------


def test_submitting_returns_quickly_without_running_the_workflow(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    queue: RecordingJobQueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[int] = []
    monkeypatch.setattr(AnalysisEngine, "run", lambda self, **kw: executed.append(1))
    started = time.perf_counter()

    response = submit_job(client, owner, sales, "total revenue by category")

    assert time.perf_counter() - started < 5
    assert response.status_code == 202
    job = response.json()
    assert response.headers["Location"] == f"/api/v1/jobs/{job['id']}"
    assert (job["status"], job["job_type"], job["dataset_id"]) == ("queued", "analysis", sales)
    assert job["result_available"] is False
    assert (job["retry_count"], job["cancellation_requested"]) == (0, False)
    assert executed == []  # the workflow never runs inside the request
    [(job_type, job_id, _task_id)] = queue.sent
    assert (job_type, str(job_id)) == (JobType.ANALYSIS, job["id"])
    # internal references are not part of the API
    assert not {"celery_task_id", "worker_hostname", "result_reference", "request_id"} & set(job)


def test_the_latest_version_is_pinned_at_submission(
    client: TestClient, owner: dict[str, str], sales: str
) -> None:
    detail = client.get(f"/api/v1/datasets/{sales}", headers=owner).json()

    job = submitted(client, owner, sales)

    assert job["dataset_version_id"] == detail["latest_version"]["id"]


def test_submitting_an_ml_job(
    client: TestClient, owner: dict[str, str], sales: str, queue: RecordingJobQueue
) -> None:
    job = submitted(client, owner, sales, job_type="ml", question="predict churn")

    assert job["job_type"] == "ml"
    assert queue.sent[0][0] is JobType.ML


def test_ml_jobs_need_the_ml_workflow(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    # no MLflow tracker configured on this server
    app = create_app(db_settings, database, storage, job_queue=RecordingJobQueue())
    with TestClient(app) as client:
        headers = register_and_login(client, "no-ml@example.com")
        dataset = upload(
            client, headers, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
        ).json()["dataset"]["id"]
        response = submit_job(client, headers, dataset, "predict churn", job_type="ml")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ML_UNAVAILABLE"


def test_submission_needs_a_configured_queue(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    with TestClient(create_app(db_settings, database, storage)) as client:
        headers = register_and_login(client, "no-queue@example.com")
        response = submit_job(client, headers, str(uuid.uuid4()), "q")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "JOB_QUEUE_UNAVAILABLE"


@pytest.mark.parametrize(
    "body",
    [
        {"job_type": "analysis"},
        {"job_type": "analysis", "question": ""},
        {"job_type": "report", "question": "q"},
        {"job_type": "ANALYSIS", "question": "q"},
        {"job_type": "analysis", "question": "q", "task": "jobs.run_ml"},
        {"job_type": "analysis", "question": "q", "owner_id": str(uuid.uuid4())},
        {"job_type": "analysis", "question": "q", "workflow_id": str(uuid.uuid4())},
    ],
)
def test_the_submission_body_is_strict(
    client: TestClient, owner: dict[str, str], sales: str, body: dict[str, Any]
) -> None:
    response = client.post(f"/api/v1/datasets/{sales}/jobs", headers=owner, json=body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_submission_requires_authentication(client: TestClient, sales: str) -> None:
    assert submit_job(client, {}, sales, "q").status_code == 401
    assert client.get(JOBS).status_code == 401
    assert client.get(f"{JOBS}/{uuid.uuid4()}").status_code == 401
    assert client.post(f"{JOBS}/{uuid.uuid4()}/cancel").status_code == 401
    assert client.get(f"{JOBS}/{uuid.uuid4()}/result").status_code == 401


def test_unknown_dataset_or_version_is_404_and_creates_nothing(
    client: TestClient, owner: dict[str, str], sales: str, queue: RecordingJobQueue
) -> None:
    missing = submit_job(client, owner, str(uuid.uuid4()), "q")
    bad_version = submit_job(client, owner, sales, "q", version_id=str(uuid.uuid4()))

    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "DATASET_NOT_FOUND")
    assert (bad_version.status_code, bad_version.json()["error"]["code"]) == (
        404, "DATASET_VERSION_NOT_FOUND",
    )  # fmt: skip
    assert queue.sent == []
    assert client.get(JOBS, headers=owner).json()["total"] == 0


def test_storage_down_at_submission_creates_no_job(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    queue = RecordingJobQueue()
    app = create_app(db_settings, database, storage, job_queue=queue)
    with TestClient(app) as client:
        headers = register_and_login(client, "storage-down@example.com")
        dataset = upload(
            client, headers, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
        ).json()["dataset"]["id"]
        app.state.storage = MemoryStorage(fail={"put"})
        response = submit_job(client, headers, dataset, "q")
        listed = client.get(JOBS, headers=headers).json()

    assert (response.status_code, response.json()["error"]["code"]) == (503, "STORAGE_UNAVAILABLE")
    assert listed["total"] == 0
    assert queue.sent == []


def test_a_failed_insert_removes_the_stored_question(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.db.repositories.jobs import JobRepository

    def broken(self: JobRepository, job: Any) -> None:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(JobRepository, "add", broken)
    before = set(_keys(storage, sales))

    response = submit_job(client, owner, sales, "q")

    assert response.status_code == 500
    assert set(_keys(storage, sales)) == before  # compensation: no orphaned question


def _keys(storage: S3ObjectStorage, dataset: str) -> list[str]:
    client = storage._client
    listed = client.list_objects_v2(Bucket=storage.bucket, Prefix=f"datasets/{dataset}/jobs/")
    return [item["Key"] for item in listed.get("Contents", [])]


# --- enqueue failure and recovery -----------------------------------------------------------------


def test_a_broker_outage_leaves_a_durable_job_that_recovery_publishes(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    queue: RecordingJobQueue,
    database: Database,
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue.broken = True
    with caplog.at_level(logging.INFO):
        job = submitted(client, owner, sales)

    assert job["status"] == "queued"  # accepted and stored, just not published yet
    assert job_row(database, job["id"])["enqueued_at"] is None
    assert "job_enqueue_failed" in caplog.text

    queue.broken = False
    client.get(f"{JOBS}/{job['id']}", headers=owner)  # within the grace period: nothing
    assert queue.sent == []
    age_job(database, job["id"], seconds=120)
    client.get(f"{JOBS}/{job['id']}", headers=owner)  # a read publishes it

    assert [str(sent[1]) for sent in queue.sent] == [job["id"]]
    assert job_row(database, job["id"])["enqueued_at"] is not None


def test_a_job_that_never_starts_is_failed_not_left_queued(
    client: TestClient, owner: dict[str, str], sales: str, database: Database
) -> None:
    job = submitted(client, owner, sales)
    age_job(database, job["id"], seconds=4000)  # past JOB_QUEUE_TIMEOUT_SECONDS

    current = client.get(f"{JOBS}/{job['id']}", headers=owner).json()

    assert (current["status"], current["error_code"]) == ("failed", "JOB_QUEUE_TIMEOUT")
    result = client.get(f"{JOBS}/{job['id']}/result", headers=owner).json()
    assert result["outcome"] is None
    assert (
        result["job"]["error_message"]
        == "The job could not be started in time. Please submit it again."
    )


def test_a_job_running_past_the_hard_limit_is_failed_on_read(
    client: TestClient, owner: dict[str, str], sales: str, database: Database
) -> None:
    job = submitted(client, owner, sales)
    from app.db.repositories.jobs import JobRepository

    with database.session() as session:
        JobRepository(session).claim(uuid.UUID(job["id"]), task_id="t", worker="w", attempt=0)
        session.commit()
    age_job(database, job["id"], seconds=2000, started_at="")

    listed = client.get(JOBS, headers=owner).json()

    [item] = listed["items"]
    assert (item["status"], item["error_code"]) == ("failed", "JOB_TIMED_OUT")


# --- reading --------------------------------------------------------------------------------------


def test_list_filters_and_paginates(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
) -> None:
    first = submitted(client, owner, sales)
    submitted(client, owner, sales)
    run(db_settings, database, storage, first)

    everything = client.get(JOBS, headers=owner).json()
    done = client.get(JOBS, headers=owner, params={"status": "succeeded"}).json()
    page = client.get(JOBS, headers=owner, params={"limit": 1, "offset": 1}).json()
    by_dataset = client.get(JOBS, headers=owner, params={"dataset_id": str(uuid.uuid4())}).json()

    assert everything["total"] == 2
    assert [j["id"] for j in done["items"]] == [first["id"]]
    assert (page["total"], len(page["items"]), page["items"][0]["id"]) == (2, 1, first["id"])
    assert by_dataset["total"] == 0
    assert client.get(JOBS, headers=owner, params={"status": "done"}).status_code == 422


def test_result_before_completion_is_a_conflict(
    client: TestClient, owner: dict[str, str], sales: str
) -> None:
    job = submitted(client, owner, sales)

    response = client.get(f"{JOBS}/{job['id']}/result", headers=owner)

    assert (response.status_code, response.json()["error"]["code"]) == (409, "JOB_NOT_FINISHED")


def test_the_result_after_the_worker_ran(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
) -> None:
    job = submitted(client, owner, sales)
    run(db_settings, database, storage, job)

    status = client.get(f"{JOBS}/{job['id']}", headers=owner).json()
    result = client.get(f"{JOBS}/{job['id']}/result", headers=owner).json()

    assert (status["status"], status["result_available"]) == ("succeeded", True)
    assert status["started_at"] <= status["completed_at"]
    assert result["job"]["id"] == job["id"]
    assert result["outcome"]["result"]["analysis_result"]["row_count"] > 0
    assert result["outcome"]["result"]["workflow_id"] == job["workflow_id"]


def test_a_lost_result_document_is_reported_not_hidden(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
) -> None:
    job = submitted(client, owner, sales)
    run(db_settings, database, storage, job)
    storage.delete(keys.job_result_key(uuid.UUID(sales), uuid.UUID(job["id"])))

    response = client.get(f"{JOBS}/{job['id']}/result", headers=owner)

    assert (response.status_code, response.json()["error"]["code"]) == (
        503, "JOB_RESULT_UNAVAILABLE",
    )  # fmt: skip


@pytest.mark.parametrize(
    "content",
    [b"not json {{", b'{"result": {"unexpected": true}}', b"[1, 2, 3]"],
    ids=["not-json", "wrong-schema", "wrong-type"],
)
def test_a_corrupt_result_document_is_reported_without_echoing_it(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
    tmp_path: Path,
    content: bytes,
) -> None:
    job = submitted(client, owner, sales)
    run(db_settings, database, storage, job)
    corrupt = tmp_path / "result.json"
    corrupt.write_bytes(content)
    key = keys.job_result_key(uuid.UUID(sales), uuid.UUID(job["id"]))
    storage.put_file(key, corrupt, content_type="application/json")

    response = client.get(f"{JOBS}/{job['id']}/result", headers=owner)

    assert (response.status_code, response.json()["error"]["code"]) == (
        503, "JOB_RESULT_UNAVAILABLE",
    )  # fmt: skip
    assert "unexpected" not in response.text


# --- cancellation ---------------------------------------------------------------------------------


def test_cancelling_a_queued_job(client: TestClient, owner: dict[str, str], sales: str) -> None:
    job = submitted(client, owner, sales)

    first = client.post(f"{JOBS}/{job['id']}/cancel", headers=owner)
    again = client.post(f"{JOBS}/{job['id']}/cancel", headers=owner)

    assert first.status_code == again.status_code == 200  # idempotent
    body = first.json()
    assert (body["status"], body["cancellation_requested"], body["error_code"]) == (
        "cancelled", True, "JOB_CANCELLED",
    )  # fmt: skip
    result = client.get(f"{JOBS}/{job['id']}/result", headers=owner).json()
    assert (result["job"]["status"], result["outcome"]) == ("cancelled", None)


def test_cancelling_a_running_job_is_a_request(
    client: TestClient, owner: dict[str, str], sales: str, database: Database
) -> None:
    job = submitted(client, owner, sales)
    from app.db.repositories.jobs import JobRepository

    with database.session() as session:
        JobRepository(session).claim(uuid.UUID(job["id"]), task_id="t", worker="w", attempt=0)
        session.commit()

    response = client.post(f"{JOBS}/{job['id']}/cancel", headers=owner)

    assert response.status_code == 202
    assert (response.json()["status"], response.json()["cancellation_requested"]) == (
        "running", True,
    )  # fmt: skip


def test_a_finished_job_cannot_be_cancelled(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
) -> None:
    job = submitted(client, owner, sales)
    run(db_settings, database, storage, job)

    response = client.post(f"{JOBS}/{job['id']}/cancel", headers=owner)

    assert (response.status_code, response.json()["error"]["code"]) == (409, "JOB_NOT_CANCELLABLE")
    assert client.get(f"{JOBS}/{job['id']}", headers=owner).json()["status"] == "succeeded"


# --- ownership ------------------------------------------------------------------------------------


def test_other_users_jobs_are_invisible(
    client: TestClient, owner: dict[str, str], intruder: dict[str, str], sales: str,
    database: Database, db_settings: Settings, storage: S3ObjectStorage,
) -> None:  # fmt: skip
    job = submitted(client, owner, sales)
    run(db_settings, database, storage, job)
    queued = submitted(client, owner, sales)

    for path in (f"{JOBS}/{job['id']}", f"{JOBS}/{job['id']}/result"):
        response = client.get(path, headers=intruder)
        assert (response.status_code, response.json()["error"]["code"]) == (404, "JOB_NOT_FOUND")
    cancel = client.post(f"{JOBS}/{queued['id']}/cancel", headers=intruder)
    assert cancel.status_code == 404
    assert client.get(JOBS, headers=intruder).json()["total"] == 0
    assert submit_job(client, intruder, sales, "q").status_code == 404  # not their dataset
    # the owner's job is untouched
    assert client.get(f"{JOBS}/{queued['id']}", headers=owner).json()["status"] == "queued"


def test_deleting_a_dataset_removes_its_jobs_and_documents(
    client: TestClient, owner: dict[str, str], sales: str, storage: S3ObjectStorage
) -> None:
    job = submitted(client, owner, sales)
    assert _keys(storage, sales)

    assert client.delete(f"/api/v1/datasets/{sales}", headers=owner).status_code == 204

    assert client.get(f"{JOBS}/{job['id']}", headers=owner).status_code == 404
    assert _keys(storage, sales) == []


# --- privacy --------------------------------------------------------------------------------------


def test_responses_and_logs_hold_no_question_or_secret(
    client: TestClient,
    owner: dict[str, str],
    sales: str,
    database: Database,
    db_settings: Settings,
    storage: S3ObjectStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    question = "confidential question about Acme merger plans"
    token = owner["Authorization"].removeprefix("Bearer ")
    with caplog.at_level(logging.DEBUG):
        job = submitted(client, owner, sales, question=question)
        run(db_settings, database, storage, job)
        status = client.get(f"{JOBS}/{job['id']}", headers=owner)

    for text in (question, token, PASSWORD):
        assert text not in status.text
        assert text not in caplog.text
        assert text not in str(job_row(database, job["id"]))


def test_publishing_after_the_response_never_raises(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    from app.services.jobs import publish_job

    queue = RecordingJobQueue()
    publish_job(database, queue, uuid.uuid4())  # unknown job: nothing to publish
    down = Database("postgresql+psycopg://nobody:nothing@127.0.0.1:1/x", connect_timeout_seconds=1)
    with caplog.at_level(logging.WARNING):
        publish_job(down, queue, uuid.uuid4())

    assert queue.sent == []
    assert "job_enqueue_failed" in caplog.text


def test_a_job_cancelled_before_publishing_is_not_published(
    client: TestClient, owner: dict[str, str], sales: str, queue: RecordingJobQueue,
    database: Database,
) -> None:  # fmt: skip
    from app.services.jobs import publish_job

    queue.broken = True
    job = submitted(client, owner, sales)
    queue.broken = False
    client.post(f"{JOBS}/{job['id']}/cancel", headers=owner)

    publish_job(database, queue, uuid.UUID(job["id"]))

    assert queue.sent == []
