"""Tracing of background jobs over HTTP against real PostgreSQL and the S3 emulator.

The worker's runner owns the tracer (the API process has none). Jobs run inline through
the real runner with the Langfuse SDK exporting into memory; no Langfuse server needed.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langfuse import Langfuse

from app.core.config import Settings
from app.db.database import Database
from app.main import create_app
from app.observability.base import NOOP_TRACER, Tracer, WorkflowTrace, WorkflowTraceStart
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from app.workers.worker import create_worker
from tests.conftest import make_settings
from tests.factories import register_and_login, upload
from tests.job_fakes import InlineJobQueue, MemoryStorage, ask, succeeded
from tests.ml_fakes import FakeTracker
from tests.tracing_fakes import RecordingTracer, everything_exported, exported, memory_tracer

pytestmark = pytest.mark.integration


@pytest.fixture
def tracing() -> Iterator[Any]:
    tracer, exporter = memory_tracer()
    yield tracer, exporter
    tracer.shutdown()


def _app(settings: Settings, database: Database, storage: S3ObjectStorage, tracer: Tracer) -> Any:
    settings = settings.model_copy(update={"ml_isolation": "inline"})
    tracker = FakeTracker()
    runner = JobRunner(
        database=database, storage=storage, settings=settings, ml_tracker=tracker, tracer=tracer
    )
    queue = InlineJobQueue(runner)
    return create_app(settings, database, storage, ml_tracker=tracker, job_queue=queue)


def _upload(client: TestClient, headers: dict[str, str], sample_data_dir: Path, name: str) -> str:
    response = upload(client, headers, (sample_data_dir / name).read_bytes(), filename=name)
    return str(response.json()["dataset"]["id"])


def test_analysis_and_ml_jobs_are_traced_and_linked(
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    sample_data_dir: Path,
    tracing: Any,
) -> None:
    tracer, exporter = tracing
    with TestClient(_app(db_settings, database, storage, tracer)) as client:
        headers = register_and_login(client, "traced@example.com")
        user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
        sales = _upload(client, headers, sample_data_dir, "sales.csv")
        churn = _upload(client, headers, sample_data_dir, "churn.csv")
        analysis = ask(client, headers, sales, "total revenue by category")
        ml = ask(client, headers, churn, "predict churn", job_type="ml")

    spans = exported(tracer, exporter)
    for body, dataset in ((analysis, sales), (ml, churn)):
        succeeded(body)
        job = body["job"]
        # one logical trace per job: its id is derived from the job's workflow id
        trace_id = Langfuse.create_trace_id(seed=job["workflow_id"])
        trace = [s for s in spans if s.trace_id == trace_id]
        assert trace, job["job_type"]
        root = next(s for s in trace if s.name == "workflow")
        assert root.trace_metadata["workflow_id"] == job["workflow_id"]
        assert root.trace_metadata["job_id"] == job["id"]
        assert root.trace_metadata["dataset_id"] == dataset
        assert root.attributes["user.id"] == user_id
    ml_result = next(
        s for s in spans
        if s.name == "workflow.result"
        and s.trace_id == Langfuse.create_trace_id(seed=ml["job"]["workflow_id"])
    )  # fmt: skip
    run_id = ml["outcome"]["result"]["ml_result"]["tracking"]["run_id"]
    assert ml_result.trace_metadata["mlflow_run_id"] == run_id == ml["job"]["mlflow_run_id"]
    assert ml_result.trace_metadata["model_id"] == ml["job"]["model_id"]
    payload = everything_exported(spans)
    for text in (
        "total revenue by category",
        "predict churn",
        headers["Authorization"],
        "Electronics",
    ):
        assert text not in payload


class _ExplodingTracer:
    name = "exploding"

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        raise ConnectionError("langfuse down")

    def shutdown(self) -> None:
        raise ConnectionError("langfuse down")


def test_a_broken_tracer_never_fails_a_job(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    with TestClient(_app(db_settings, database, storage, _ExplodingTracer())) as client:
        headers = register_and_login(client, "untraced@example.com")
        sales = _upload(client, headers, sample_data_dir, "sales.csv")
        body = ask(client, headers, sales, "total revenue by category")

    assert body["job"]["status"] == "succeeded"
    assert succeeded(body)["status"] == "succeeded"


def test_the_api_has_no_tracer_and_the_worker_shuts_its_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    application = create_app(make_settings())
    assert not hasattr(application.state, "tracer")  # workflows (and tracing) run in workers

    settings = make_settings(celery_broker_url="memory://")
    assert create_worker(settings, storage=MemoryStorage()).tracer is NOOP_TRACER

    tracer = RecordingTracer()
    shutdowns: list[bool] = []
    tracer.shutdown = lambda: shutdowns.append(True)  # type: ignore[method-assign]
    worker = create_worker(settings, storage=MemoryStorage(), tracer=tracer)
    with caplog.at_level(logging.INFO):
        worker.shutdown()

    assert shutdowns == [True]
    assert "worker_shutdown" in caplog.text
