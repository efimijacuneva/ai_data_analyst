"""Tracing over HTTP against real PostgreSQL and the S3 emulator (Langfuse SDK exporting
into memory; no Langfuse server needed)."""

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
from app.observability.base import NOOP_TRACER, WorkflowTrace, WorkflowTraceStart
from app.services.storage.s3 import S3ObjectStorage
from tests.conftest import make_settings
from tests.factories import DATASETS, register_and_login, upload
from tests.ml_fakes import FakeTracker
from tests.tracing_fakes import RecordingTracer, everything_exported, exported, memory_tracer

pytestmark = pytest.mark.integration


@pytest.fixture
def tracing() -> Iterator[Any]:
    tracer, exporter = memory_tracer()
    yield tracer, exporter
    tracer.shutdown()


def _app(settings: Settings, database: Database, storage: S3ObjectStorage, **kw: Any) -> Any:
    settings = settings.model_copy(update={"ml_isolation": "inline"})
    return create_app(settings, database, storage, ml_tracker=FakeTracker(), **kw)


def _ask(client: TestClient, headers: dict[str, str], dataset: str, question: str) -> Any:
    return client.post(
        f"{DATASETS}/{dataset}/workflow", headers=headers, json={"question": question}
    )


def _upload(client: TestClient, headers: dict[str, str], sample_data_dir: Path, name: str) -> str:
    response = upload(client, headers, (sample_data_dir / name).read_bytes(), filename=name)
    return str(response.json()["dataset"]["id"])


def test_analysis_and_ml_workflows_are_traced_and_linked(
    db_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    sample_data_dir: Path,
    tracing: Any,
) -> None:
    tracer, exporter = tracing
    with TestClient(_app(db_settings, database, storage, tracer=tracer)) as client:
        headers = register_and_login(client, "traced@example.com")
        user_id = client.get("/api/v1/auth/me", headers=headers).json()["id"]
        sales = _upload(client, headers, sample_data_dir, "sales.csv")
        churn = _upload(client, headers, sample_data_dir, "churn.csv")
        analysis = _ask(client, headers, sales, "total revenue by category").json()
        ml = _ask(client, headers, churn, "predict churn").json()

    spans = exported(tracer, exporter)
    for body, dataset in ((analysis, sales), (ml, churn)):
        assert body["status"] == "succeeded"
        trace_id = Langfuse.create_trace_id(seed=body["workflow_id"])
        trace = [s for s in spans if s.trace_id == trace_id]
        assert trace, body["route"]
        root = next(s for s in trace if s.name == "workflow")
        assert root.trace_metadata["workflow_id"] == body["workflow_id"]
        assert root.trace_metadata["dataset_id"] == dataset
        assert root.attributes["user.id"] == user_id
    ml_result = next(
        s for s in spans
        if s.name == "workflow.result"
        and s.trace_id == Langfuse.create_trace_id(seed=ml["workflow_id"])
    )  # fmt: skip
    assert ml_result.trace_metadata["mlflow_run_id"] == ml["ml_result"]["tracking"]["run_id"]
    assert ml_result.trace_metadata["model_id"] == ml["ml_result"]["model_id"]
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


def test_a_broken_tracer_never_turns_a_request_into_a_500(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    with TestClient(_app(db_settings, database, storage, tracer=_ExplodingTracer())) as client:
        headers = register_and_login(client, "untraced@example.com")
        sales = _upload(client, headers, sample_data_dir, "sales.csv")
        response = _ask(client, headers, sales, "total revenue by category")

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"


def test_app_starts_without_langfuse_and_shuts_the_tracer_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert create_app(make_settings()).state.tracer is NOOP_TRACER

    tracer = RecordingTracer()
    shutdowns: list[bool] = []
    tracer.shutdown = lambda: shutdowns.append(True)  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO), TestClient(create_app(make_settings(), tracer=tracer)):
        pass

    assert shutdowns == [True]
    startup = next(r for r in caplog.records if r.getMessage() == "application_startup")
    assert startup.__dict__["observability"] == "recording"
