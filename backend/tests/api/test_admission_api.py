"""Admission control through the API and the job runner: busy answers, bounds, recovery.

Slots are taken here the way other processes' operations would take them (directly in the
process's store, which is in-memory without a broker); the Redis store itself is covered by
tests/integration/test_admission_redis.py.
"""

import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.admission import Kind, get_admission
from app.core.config import Settings
from app.db.database import Database
from app.db.models.job import JobType
from app.main import create_app
from app.services.ml.errors import MLTrainingFailedError
from app.services.ml.isolation import TrainingReport, TrainingTask
from app.services.ml.plan import MLPlan
from app.services.ml.service import MLService, build_runner
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.api.test_ml_models import CLASSIFICATION, _client, train
from tests.factories import DATASETS, register_and_login, upload
from tests.job_fakes import JOBS, InlineJobQueue, ask, run_like_the_worker, submit_job
from tests.ml_fakes import FakeTracker, synthetic_csv

COUNT_PLAN = {"aggregations": [{"function": "count", "alias": "rows"}]}


@pytest.fixture
def tracker() -> FakeTracker:
    return FakeTracker()


@pytest.fixture
def settings(db_settings: Settings) -> Settings:
    # Requests do not wait (busy at once); jobs wait two seconds.
    return db_settings.model_copy(
        update={
            "ml_isolation": "inline",
            "admission_request_wait_seconds": 0,
            "admission_job_wait_seconds": 2,
        }
    )


@pytest.fixture
def client(
    settings: Settings, database: Database, storage: S3ObjectStorage, tracker: FakeTracker
) -> Iterator[TestClient]:
    with _client(settings, database, storage, ml_tracker=tracker) as test_client:
        yield test_client


@pytest.fixture
def owner(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "admission@example.com")


@pytest.fixture
def dataset(client: TestClient, owner: dict[str, str]) -> str:
    response = upload(client, owner, synthetic_csv(), filename="customers.csv")
    assert response.status_code == 201, response.text
    return str(response.json()["dataset"]["id"])


@contextmanager
def occupied(settings: Settings, kind: Kind) -> Iterator[None]:
    """Every slot of the kind taken, as by other operations elsewhere."""
    admission = get_admission(settings)
    store, slots = admission._store, admission.slots(kind)
    tokens = [f"elsewhere-{index}" for index in range(slots)]
    for token in tokens:
        assert store.acquire(kind, token, slots, 60)
    try:
        yield
    finally:
        for token in tokens:
            store.release(kind, token)


def _assert_busy(response: Any, kind: str) -> None:
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "SERVER_BUSY"
    assert error["details"] == {"operation": kind, "retry_after_seconds": 10}
    assert response.headers["Retry-After"] == "10"


def test_a_training_answers_server_busy_while_every_slot_is_taken(
    client: TestClient, owner: dict[str, str], dataset: str, settings: Settings,
    tracker: FakeTracker,
) -> None:  # fmt: skip
    with occupied(settings, "training"):
        busy = train(client, owner, dataset, CLASSIFICATION)

    _assert_busy(busy, "training")
    assert tracker.requests == []  # nothing was trained or logged
    assert train(client, owner, dataset, CLASSIFICATION).status_code == 201  # free again


def test_an_upload_answers_server_busy_and_creates_nothing(
    client: TestClient, owner: dict[str, str], settings: Settings
) -> None:
    with occupied(settings, "upload"):
        busy = upload(client, owner, synthetic_csv(), filename="busy.csv")

    _assert_busy(busy, "upload")
    assert client.get(DATASETS, headers=owner).json()["total"] == 0


def test_a_query_answers_server_busy_while_every_slot_is_taken(
    client: TestClient, owner: dict[str, str], dataset: str, settings: Settings
) -> None:
    query = f"{DATASETS}/{dataset}/query"
    with occupied(settings, "query"):
        busy = client.post(query, headers=owner, json={"plan": COUNT_PLAN})

    _assert_busy(busy, "query")
    assert client.post(query, headers=owner, json={"plan": COUNT_PLAN}).status_code == 200


def test_an_invalid_plan_is_rejected_without_waiting_for_a_slot(
    client: TestClient, owner: dict[str, str], dataset: str, settings: Settings
) -> None:
    with occupied(settings, "training"):
        response = train(client, owner, dataset, {**CLASSIFICATION, "target_column": "nope"})

    assert response.status_code == 422  # validated first: a slot is only for real work


def _owner_id(client: TestClient, owner: dict[str, str]) -> uuid.UUID:
    return uuid.UUID(client.get("/api/v1/auth/me", headers=owner).json()["id"])


def test_overlapping_trainings_run_one_at_a_time(
    client: TestClient, owner: dict[str, str], dataset: str, settings: Settings,
    database: Database, storage: S3ObjectStorage, tracker: FakeTracker,
) -> None:  # fmt: skip
    patient = settings.model_copy(update={"admission_request_wait_seconds": 30})
    inner = build_runner(patient)
    lock, active, peak = threading.Lock(), [0], [0]

    def runner(task: TrainingTask) -> TrainingReport:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            time.sleep(0.2)  # long enough for the others to arrive
            return inner(task)
        finally:
            with lock:
                active[0] -= 1

    owner_id, plan = _owner_id(client, owner), MLPlan.model_validate(CLASSIFICATION)
    errors: list[BaseException] = []

    def work() -> None:
        try:
            with database.session() as session:
                service = MLService(session, storage, patient, tracker=tracker, runner=runner)
                service.train(owner_id=owner_id, dataset_id=uuid.UUID(dataset), plan=plan)
        except BaseException as exc:  # collected for the assertions
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert errors == []
    assert peak[0] == 1  # three requests at once, one training at a time
    assert len(tracker.requests) == 3


def test_a_failed_training_returns_its_slot(
    client: TestClient, owner: dict[str, str], dataset: str, settings: Settings,
    database: Database, storage: S3ObjectStorage, tracker: FakeTracker,
) -> None:  # fmt: skip
    def failing(task: TrainingTask) -> TrainingReport:
        raise MLTrainingFailedError()

    with database.session() as session, pytest.raises(MLTrainingFailedError):
        MLService(session, storage, settings, tracker=tracker, runner=failing).train(
            owner_id=_owner_id(client, owner),
            dataset_id=uuid.UUID(dataset),
            plan=MLPlan.model_validate(CLASSIFICATION),
        )

    assert get_admission(settings)._store.holders("training") == 0


def _churn(client: TestClient, owner: dict[str, str], sample_data_dir: Path) -> str:
    churn = upload(
        client, owner, (sample_data_dir / "churn.csv").read_bytes(), filename="churn.csv"
    )
    assert churn.status_code == 201, churn.text
    return str(churn.json()["dataset"]["id"])


def test_a_job_that_gets_no_slot_in_time_fails_server_busy(
    client: TestClient, owner: dict[str, str], settings: Settings, sample_data_dir: Path
) -> None:
    dataset = _churn(client, owner, sample_data_dir)

    started = time.monotonic()
    with occupied(settings, "training"):
        body = ask(client, owner, dataset, "Predict churn", job_type="ml")

    assert body["job"]["status"] == "failed"
    assert body["job"]["error_code"] == "SERVER_BUSY"
    assert time.monotonic() - started >= 2  # it waited ADMISSION_JOB_WAIT_SECONDS, not 0


def test_a_job_cancelled_while_waiting_for_a_slot_ends_cancelled(
    settings: Settings, database: Database, storage: S3ObjectStorage, tracker: FakeTracker,
    sample_data_dir: Path,
) -> None:  # fmt: skip
    patient = settings.model_copy(update={"admission_job_wait_seconds": 120})
    queue = InlineJobQueue()  # publishes only: the job runs below, in its own thread
    runner = JobRunner(database=database, storage=storage, settings=patient, ml_tracker=tracker)
    app = create_app(patient, database, storage, job_queue=queue, ml_tracker=tracker)

    with TestClient(app) as client, occupied(patient, "training"):
        owner = register_and_login(client, "cancel-wait@example.com")
        submitted = submit_job(
            client, owner, _churn(client, owner, sample_data_dir), "Predict churn", job_type="ml"
        )
        job_id = uuid.UUID(submitted.json()["id"])
        worker = threading.Thread(target=run_like_the_worker, args=(runner, JobType.ML, job_id))
        worker.start()
        deadline = time.monotonic() + 15
        while client.get(f"{JOBS}/{job_id}", headers=owner).json()["status"] != "running":
            assert time.monotonic() < deadline, "the job never started"
            time.sleep(0.1)
        started = time.monotonic()
        assert client.post(f"{JOBS}/{job_id}/cancel", headers=owner).status_code in (200, 202)
        worker.join(30)

        job = client.get(f"{JOBS}/{job_id}", headers=owner).json()

    assert not worker.is_alive()
    assert job["status"] == "cancelled"
    assert time.monotonic() - started < 15  # stopped waiting soon after the request
    assert tracker.requests == []  # nothing was trained
