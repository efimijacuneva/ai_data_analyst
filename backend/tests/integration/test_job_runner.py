"""The worker side of a job on real PostgreSQL and the S3 emulator.

Jobs are submitted through the API with a recording queue (nothing runs in the request),
then executed by the real ``JobRunner`` exactly as a Celery task would call it: with the
job id, an attempt number and a task id. LLM calls use the offline fake provider.
"""

import logging
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langfuse import Langfuse
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.agents.demo import demo_responder
from app.agents.models import StepRecord, WorkflowError
from app.agents.state import WorkflowState
from app.agents.workflow import AnalysisWorkflow
from app.core.config import Settings
from app.db.database import Database
from app.db.models.job import JobStatus, JobType
from app.db.repositories.jobs import JobRepository
from app.llm.base import StructuredRequest
from app.llm.errors import LLMUnavailableError
from app.llm.providers.fake import FakeLLMProvider, FakeReply
from app.main import create_app
from app.services.analysis.service import AnalysisEngine
from app.services.jobs import load_document
from app.services.storage import keys
from app.services.storage.base import StorageUnavailableError
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import DONE, JobInfrastructureError, JobRunner
from tests.conftest import UNREACHABLE_DATABASE_URL
from tests.factories import register_and_login, upload
from tests.job_fakes import RecordingJobQueue, job_row, run_like_the_worker, submit_job
from tests.ml_fakes import FakeTracker
from tests.tracing_fakes import exported, memory_tracer

pytestmark = pytest.mark.integration


@pytest.fixture
def settings(db_settings: Settings) -> Settings:
    return db_settings.model_copy(update={"ml_isolation": "inline"})


@pytest.fixture
def tracker() -> FakeTracker:
    return FakeTracker()


@pytest.fixture
def queue() -> RecordingJobQueue:
    return RecordingJobQueue()


@pytest.fixture
def client(
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    tracker: FakeTracker,
    queue: RecordingJobQueue,
) -> Iterator[TestClient]:
    app = create_app(settings, database, storage, ml_tracker=tracker, job_queue=queue)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def owner(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "worker-owner@example.com")


@pytest.fixture
def uploaded(client: TestClient, owner: dict[str, str], sample_data_dir: Path) -> Any:
    def _upload(name: str) -> str:
        response = upload(client, owner, (sample_data_dir / name).read_bytes(), filename=name)
        return str(response.json()["dataset"]["id"])

    return _upload


def submit(
    client: TestClient,
    owner: dict[str, str],
    dataset: str,
    question: str,
    job_type: str = "analysis",
) -> uuid.UUID:
    response = submit_job(client, owner, dataset, question, job_type=job_type)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"  # nothing ran in the request
    return uuid.UUID(response.json()["id"])


def make_runner(settings: Settings, database: Database, storage: Any, **kw: Any) -> JobRunner:
    return JobRunner(database=database, storage=storage, settings=settings, **kw)


def provider(**script: list[FakeReply]) -> FakeLLMProvider:
    return FakeLLMProvider(script=script, responder=demo_responder)  # type: ignore[arg-type]


class FlakyRoute:
    """The first ``failures`` routing calls fail as a provider outage, then the demo model."""

    def __init__(self, failures: int) -> None:
        self.failures = failures

    def __call__(self, request: StructuredRequest) -> FakeReply:
        if request.task == "route" and self.failures > 0:
            self.failures -= 1
            return LLMUnavailableError()
        return demo_responder(request)


class Hook:
    """Runs ``action`` on the first LLM call of ``task`` (to change state mid-run)."""

    def __init__(self, task: str, action: Any) -> None:
        self.task, self.action, self.done = task, action, False

    def __call__(self, request: StructuredRequest) -> FakeReply:
        if request.task == self.task and not self.done:
            self.done = True
            self.action()
        return demo_responder(request)


class FailingStorage:
    """The real storage, except ``operation`` fails for keys ending with ``suffix``."""

    def __init__(self, inner: S3ObjectStorage, operation: str, suffix: str) -> None:
        self._inner, self._operation, self._suffix = inner, operation, suffix

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._inner, name)

        def call(key: str, *args: Any, **kwargs: Any) -> Any:
            if name == self._operation and key.endswith(self._suffix):
                raise StorageUnavailableError()
            return method(key, *args, **kwargs)

        return call


# --- the happy paths ------------------------------------------------------------------------------


def test_the_worker_executes_a_submitted_analysis_job(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    queue: RecordingJobQueue,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sales = uploaded("sales.csv")
    job_id = submit(client, owner, sales, "total revenue by category")
    [(job_type, sent_id, task_id)] = queue.sent
    assert (job_type, sent_id) == (JobType.ANALYSIS, job_id)

    with caplog.at_level(logging.INFO):
        decision = make_runner(settings, database, storage).run(
            job_id, job_type, attempt=0, task_id=task_id, worker="celery@w1"
        )

    assert decision == DONE
    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["retry_count"]) == ("succeeded", None, 0)
    assert (row["celery_task_id"], row["worker_hostname"]) == (task_id, "celery@w1")
    assert row["result_reference"] == keys.job_result_key(uuid.UUID(sales), job_id)
    # the question lives in object storage, never in the jobs table
    assert "total revenue" not in str(row)
    stored = load_document(storage, keys.job_request_key(uuid.UUID(sales), job_id))
    assert stored == {"question": "total revenue by category"}
    result = client.get(f"/api/v1/jobs/{job_id}/result", headers=owner).json()
    assert result["outcome"]["result"]["workflow_id"] == str(row["workflow_id"])
    events = [r.getMessage() for r in caplog.records if r.name.startswith("app.workers")]
    assert events == ["job_started", "job_finished"]
    assert "total revenue" not in caplog.text


def test_an_ml_job_records_its_model_and_mlflow_run(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    tracker: FakeTracker,
) -> None:
    job_id = submit(client, owner, uploaded("churn.csv"), "predict churn", "ml")

    make_runner(settings, database, storage, ml_tracker=tracker).run(job_id, JobType.ML, attempt=0)

    row = job_row(database, job_id)
    assert row["status"] == "succeeded"
    [request] = tracker.requests
    assert request.tags["ada.workflow_id"] == str(row["workflow_id"])  # MLflow <-> job
    with database.engine.connect() as connection:
        model = connection.execute(
            text("SELECT id, workflow_id, mlflow_run_id FROM ml_models")
        ).one()
    assert (model.id, model.workflow_id, model.mlflow_run_id) == (
        row["model_id"], row["workflow_id"], row["mlflow_run_id"],
    )  # fmt: skip


# --- duplicate delivery / idempotency -------------------------------------------------------------


def test_a_redelivered_message_never_runs_the_workflow_twice(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runs: list[int] = []
    original = AnalysisEngine.run

    def spy(self: AnalysisEngine, **kwargs: Any) -> Any:
        runs.append(1)
        return original(self, **kwargs)

    monkeypatch.setattr(AnalysisEngine, "run", spy)
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    runner = make_runner(settings, database, storage)

    runner.run(job_id, JobType.ANALYSIS, attempt=0)
    with caplog.at_level(logging.INFO):
        assert runner.run(job_id, JobType.ANALYSIS, attempt=0) == DONE

    assert runs == [1]
    skipped = [r for r in caplog.records if r.getMessage() == "job_skipped"]
    assert [r.__dict__["reason"] for r in skipped] == ["already_succeeded"]


def test_concurrent_duplicate_deliveries_execute_once(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    tracker: FakeTracker,
) -> None:
    job_id = submit(client, owner, uploaded("churn.csv"), "predict churn", "ml")
    runner = make_runner(settings, database, storage, ml_tracker=tracker)
    barrier = threading.Barrier(4)

    def deliver() -> None:
        barrier.wait()
        runner.run(job_id, JobType.ML, attempt=0)

    threads = [threading.Thread(target=deliver) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert job_row(database, job_id)["status"] == "succeeded"
    assert len(tracker.requests) == 1  # one MLflow run
    with database.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM ml_models")).scalar() == 1


@pytest.mark.parametrize(("delivered_as", "reason"), [(JobType.ML, "job_type_mismatch")])
def test_a_message_for_the_wrong_task_is_ignored(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    caplog: pytest.LogCaptureFixture,
    delivered_as: JobType,
    reason: str,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    runner = make_runner(settings, database, storage)

    with caplog.at_level(logging.INFO):
        runner.run(job_id, delivered_as, attempt=0)
        runner.run(uuid.uuid4(), JobType.ANALYSIS, attempt=0)

    assert job_row(database, job_id)["status"] == "queued"
    reasons = [r.__dict__["reason"] for r in caplog.records if r.getMessage() == "job_skipped"]
    assert reasons == [reason, "not_found"]


# --- retries --------------------------------------------------------------------------------------


def test_a_transient_provider_failure_is_retried_with_the_same_workflow(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    tracer, exporter = memory_tracer()
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    fake = FakeLLMProvider(responder=FlakyRoute(failures=1))
    runner = make_runner(settings, database, storage, provider=fake, tracer=tracer)

    first = runner.run(job_id, JobType.ANALYSIS, attempt=0)
    row = job_row(database, job_id)
    assert first.retry_in == 10.0
    assert (row["status"], row["retry_count"], row["started_at"]) == ("queued", 1, None)

    assert runner.run(job_id, JobType.ANALYSIS, attempt=1) == DONE
    row = job_row(database, job_id)
    assert (row["status"], row["retry_count"]) == ("succeeded", 1)

    spans = exported(tracer, exporter)
    tracer.shutdown()
    roots = [s for s in spans if s.name == "workflow"]
    # both attempts belong to one logical trace, derived from the job's stable workflow id
    assert {s.trace_id for s in roots} == {Langfuse.create_trace_id(seed=str(row["workflow_id"]))}
    assert len(roots) == 2


def test_retries_are_bounded(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    fake = FakeLLMProvider(responder=FlakyRoute(failures=99))
    runner = make_runner(settings, database, storage, provider=fake)

    attempts = run_like_the_worker(runner, JobType.ANALYSIS, job_id, max_retries=2)

    assert attempts == 3  # the first run and CELERY_TASK_MAX_RETRIES=2 retries
    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["retry_count"]) == (
        "failed",
        "LLM_UNAVAILABLE",
        2,
    )
    assert len([r for r in fake.requests if r.task == "route"]) == 3


def test_a_republished_message_cannot_reset_the_retry_budget(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    fake = FakeLLMProvider(responder=FlakyRoute(failures=99))
    runner = make_runner(settings, database, storage, provider=fake)
    assert runner.run(job_id, JobType.ANALYSIS, attempt=0).retry_in is not None
    assert runner.run(job_id, JobType.ANALYSIS, attempt=1).retry_in is not None
    assert job_row(database, job_id)["retry_count"] == 2
    runner.message_lost(job_id)  # the retry message was lost; reconciliation republishes

    # the fresh message's own counter starts at 0 again
    decision = runner.run(job_id, JobType.ANALYSIS, attempt=0)

    assert decision == DONE
    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["retry_count"]) == (
        "failed", "LLM_UNAVAILABLE", 2,
    )  # fmt: skip
    assert len([r for r in fake.requests if r.task == "route"]) == 3


def test_a_permanent_failure_is_not_retried(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "which region should we expand into")

    decision = make_runner(settings, database, storage).run(job_id, JobType.ANALYSIS, attempt=0)

    assert decision == DONE
    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["retry_count"]) == (
        "failed", "UNSUPPORTED_REQUEST", 0,
    )  # fmt: skip
    failure = load_document(storage, row["result_reference"])["failure"]
    assert failure["code"] == "UNSUPPORTED_REQUEST"


def test_an_attempt_that_reached_training_is_never_retried(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("churn.csv"), "predict churn", "ml")
    runner = make_runner(settings, database, storage)
    with database.session() as session:
        job = JobRepository(session).claim(job_id, task_id=None, worker=None, attempt=0)
        session.commit()
    assert job is not None
    error = WorkflowError(kind="provider", code="LLM_UNAVAILABLE", message="m", node="n")
    state = WorkflowState(
        workflow_id=job.workflow_id, user_id=job.owner_id, dataset_id=job.dataset_id,
        user_question="q", status="failed", fatal_error=error,
        steps=[StepRecord(node="ml_trainer", status="ok", duration_ms=1)],
    )  # fmt: skip

    assert runner._record(job, state, 0, 0.0) == DONE
    assert job_row(database, job_id)["status"] == "failed"


def test_storage_briefly_unavailable_for_the_input_is_retried(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    broken = FailingStorage(storage, "download_file", "request.json")

    decision = make_runner(settings, database, broken).run(job_id, JobType.ANALYSIS, attempt=0)

    assert decision.retry_in == 10.0
    assert job_row(database, job_id)["status"] == "queued"


def test_the_database_down_before_claiming_raises_for_a_task_retry(
    settings: Settings, storage: S3ObjectStorage
) -> None:
    down = Database(UNREACHABLE_DATABASE_URL, connect_timeout_seconds=1)

    with pytest.raises(JobInfrastructureError):
        make_runner(settings, down, storage).run(uuid.uuid4(), JobType.ANALYSIS, attempt=0)


# --- permanent failures ---------------------------------------------------------------------------


def test_a_missing_input_fails_the_job(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    sales = uploaded("sales.csv")
    job_id = submit(client, owner, sales, "total revenue by category")
    storage.delete(keys.job_request_key(uuid.UUID(sales), job_id))

    make_runner(settings, database, storage).run(job_id, JobType.ANALYSIS, attempt=0)

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_INPUT_UNAVAILABLE")
    assert row["result_reference"] is None


def test_a_crash_outside_the_graph_fails_the_job_safely(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def crash(self: AnalysisWorkflow, **kwargs: Any) -> None:
        raise RuntimeError("secret detail /app/x.py")

    monkeypatch.setattr(AnalysisWorkflow, "run", crash)
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")

    with caplog.at_level(logging.INFO):
        make_runner(settings, database, storage).run(job_id, JobType.ANALYSIS, attempt=0)

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_EXECUTION_FAILED")
    assert "secret detail" not in str(row)
    assert "secret detail" not in caplog.text


def test_a_result_that_cannot_be_stored_fails_the_job(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    broken = FailingStorage(storage, "put_file", "result.json")

    make_runner(settings, database, broken).run(job_id, JobType.ANALYSIS, attempt=0)

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_RESULT_UNAVAILABLE")


@pytest.mark.parametrize(
    ("job_type", "dataset", "question"),
    [
        ("analysis", "churn.csv", "predict churn"),  # an analysis job may not train
        ("ml", "sales.csv", "total revenue by category"),
    ],
)
def test_the_job_type_restricts_the_workflow_route(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    tracker: FakeTracker,
    job_type: str,
    dataset: str,
    question: str,
) -> None:
    job_id = submit(client, owner, uploaded(dataset), question, job_type)

    make_runner(settings, database, storage, ml_tracker=tracker).run(
        job_id, JobType(job_type), attempt=0
    )

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_TYPE_MISMATCH")
    failure = load_document(storage, row["result_reference"])["failure"]
    assert [s["node"] for s in failure["steps"]] == ["orchestrator", "handle_failure"]
    assert tracker.requests == []  # nothing was trained


# --- cancellation and time limits -----------------------------------------------------------------


def test_cancellation_while_queued_prevents_execution(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[int] = []
    monkeypatch.setattr(AnalysisWorkflow, "run", lambda self, **kw: runs.append(1))
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    assert client.post(f"/api/v1/jobs/{job_id}/cancel", headers=owner).status_code == 200

    make_runner(settings, database, storage).run(job_id, JobType.ANALYSIS, attempt=0)

    assert runs == []
    assert job_row(database, job_id)["status"] == "cancelled"


def test_cancellation_while_running_stops_at_the_next_step(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[int] = []
    monkeypatch.setattr(AnalysisEngine, "run", lambda self, **kw: executed.append(1))
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")

    def cancel() -> None:  # the user cancels while the router's LLM call is in flight
        response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=owner)
        assert response.status_code == 202
        assert response.json()["cancellation_requested"] is True

    fake = FakeLLMProvider(responder=Hook("route", cancel))
    make_runner(settings, database, storage, provider=fake).run(job_id, JobType.ANALYSIS, attempt=0)

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"], row["result_reference"]) == (
        "cancelled", "JOB_CANCELLED", None,
    )  # fmt: skip
    assert executed == []  # stopped before the query ran
    assert [r.task for r in fake.requests] == ["route"]


def test_the_soft_time_limit_stops_the_workflow_between_steps(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    ticks = iter([0.0])  # started at t=0; every later reading is past the deadline

    def clock() -> float:
        return next(ticks, 10_000.0)

    make_runner(settings, database, storage, monotonic=clock).run(
        job_id, JobType.ANALYSIS, attempt=0
    )

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_TIMED_OUT")
    failure = load_document(storage, row["result_reference"])["failure"]
    assert (failure["kind"], failure["node"]) == ("interrupted", "orchestrator")


def test_a_late_result_for_a_job_that_was_failed_meanwhile_is_discarded(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sales = uploaded("sales.csv")
    job_id = submit(client, owner, sales, "total revenue by category")

    def reconciled() -> None:  # reconciliation declares the job timed out mid-run
        with database.session() as session:
            JobRepository(session).fail(
                job_id, sources={JobStatus.RUNNING}, code="JOB_TIMED_OUT", message="late"
            )
            session.commit()

    fake = FakeLLMProvider(responder=Hook("report", reconciled))
    with caplog.at_level(logging.INFO):
        make_runner(settings, database, storage, provider=fake).run(
            job_id, JobType.ANALYSIS, attempt=0
        )

    row = job_row(database, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "JOB_TIMED_OUT")
    assert not storage.exists(keys.job_result_key(uuid.UUID(sales), job_id))
    assert "job_result_discarded" in caplog.text


def test_a_state_write_that_fails_is_logged_and_left_to_reconciliation(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sales = uploaded("sales.csv")
    job_id = submit(client, owner, sales, "total revenue by category")

    def db_down(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    monkeypatch.setattr(JobRepository, "succeed", db_down)
    with caplog.at_level(logging.INFO):
        make_runner(settings, database, storage).run(job_id, JobType.ANALYSIS, attempt=0)

    assert job_row(database, job_id)["status"] == "running"
    assert not storage.exists(keys.job_result_key(uuid.UUID(sales), job_id))
    assert "job_state_write_failed" in caplog.text


def test_a_lost_retry_message_is_marked_for_republishing(
    client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
) -> None:
    job_id = submit(client, owner, uploaded("sales.csv"), "total revenue by category")
    assert job_row(database, job_id)["enqueued_at"] is not None

    make_runner(settings, database, storage).message_lost(job_id)

    assert job_row(database, job_id)["enqueued_at"] is None
