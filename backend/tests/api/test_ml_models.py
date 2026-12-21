"""ML endpoints over HTTP against real PostgreSQL and the S3 emulator.

MLflow is replaced by an in-memory tracker (no tracking infrastructure needed; the real
MLflow client is tested against a temporary SQLite store in the unit tests). Training
runs inline so the whole path is measured.
"""

import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.db.database import Database
from app.main import create_app
from app.services.ml.artifacts import MODEL_FILE
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.factories import DATASETS, register_and_login, upload
from tests.job_fakes import InlineJobQueue, ask, succeeded
from tests.ml_fakes import FakeTracker, synthetic_csv, synthetic_frame
from tests.process_helpers import wait_until

pytestmark = pytest.mark.integration

FEATURES = ["age", "income", "segment", "active"]
CLASSIFICATION: dict[str, Any] = {
    "task_type": "classification",
    "target_column": "label",
    "feature_columns": FEATURES,
    "model_families": ["logistic_regression", "random_forest_classifier"],
}
REGRESSION: dict[str, Any] = {
    "task_type": "regression",
    "target_column": "spend",
    "feature_columns": FEATURES,
    "model_families": ["linear_regression"],
}
ROW: dict[str, Any] = {"age": 41.5, "income": 90_000, "segment": "a", "active": True}


@pytest.fixture
def tracker() -> FakeTracker:
    return FakeTracker()


def _client(settings: Settings, database: Database, storage: S3ObjectStorage, **kw: Any) -> Any:
    # Jobs (the workflow's ML route) run inline through the real runner, same tracker.
    runner = JobRunner(
        database=database, storage=storage, settings=settings, ml_tracker=kw.get("ml_tracker")
    )
    queue = InlineJobQueue(runner)
    return TestClient(create_app(settings, database, storage, job_queue=queue, **kw))


@pytest.fixture
def ml_settings(db_settings: Settings) -> Settings:
    return db_settings.model_copy(update={"ml_isolation": "inline", "ml_max_prediction_rows": 5})


@pytest.fixture
def client(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, tracker: FakeTracker
) -> Iterator[TestClient]:
    with _client(ml_settings, database, storage, ml_tracker=tracker) as test_client:
        yield test_client


@pytest.fixture
def owner(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "ml-owner@example.com")


@pytest.fixture
def dataset(client: TestClient, owner: dict[str, str]) -> str:
    response = upload(client, owner, synthetic_csv(), filename="customers.csv")
    assert response.status_code == 201, response.text
    return str(response.json()["dataset"]["id"])


def train(
    client: TestClient, headers: dict[str, str], dataset_id: str, plan: dict[str, Any], **extra: Any
) -> Any:
    return client.post(
        f"{DATASETS}/{dataset_id}/models", headers=headers, json={"plan": plan, **extra}
    )


@pytest.fixture
def model(client: TestClient, owner: dict[str, str], dataset: str) -> dict[str, Any]:
    response = train(client, owner, dataset, CLASSIFICATION)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def predict(
    client: TestClient, headers: dict[str, str], model_id: str, rows: list[dict[str, Any]]
) -> Any:
    return client.post(
        f"/api/v1/models/{model_id}/predictions", headers=headers, json={"rows": rows}
    )


# --- training ----------------------------------------------------------------------------------


def test_train_classifier(model: dict[str, Any], tracker: FakeTracker, dataset: str) -> None:
    evaluation = model["evaluation"]

    assert model["dataset_id"] == dataset
    assert model["plan"]["plan_version"] == "ml-plan-v1"
    assert [c["model_family"] for c in evaluation["candidates"]] == [
        "logistic_regression", "random_forest_classifier",
    ]  # fmt: skip
    assert evaluation["rows_used"] == 400
    assert set(evaluation["class_distribution"]) == {"no", "yes"}
    assert evaluation["test_metrics"]["accuracy"] > 0.6
    assert evaluation["confusion_matrix"]["labels"] == ["no", "yes"]
    assert {c["name"] for c in model["charts"]} == {
        "metric_comparison", "confusion_matrix", "feature_importance",
    }  # fmt: skip
    [request] = tracker.requests
    assert model["tracking"]["run_id"].startswith("run0000")  # the tracker's run, returned as is
    assert (tracker.artifact_dir(model["tracking"]["run_id"]) / "model.skops").is_file()
    assert request.tags["ada.dataset_id"] == dataset
    assert request.tags["ada.model_id"] == model["model_id"]
    assert request.tags["ada.plan_version"] == "ml-plan-v1"
    assert request.params["feature_columns"] == FEATURES
    assert request.params["random_seed"] == 42
    assert "test_accuracy" in request.metrics
    assert {c.name for c in request.candidates} == {
        "logistic_regression",
        "random_forest_classifier",
    }
    assert set(request.documents) == {"ml_plan.json", "evaluation.json"}


def test_mlflow_receives_no_secrets_or_rows(model: dict[str, Any], tracker: FakeTracker) -> None:
    [request] = tracker.requests
    rendered = str([request.tags, request.params, request.metrics, request.documents])

    for forbidden in ("password", "Bearer", "secret", "jwt"):
        assert forbidden not in rendered.lower()
    frame = synthetic_frame()
    assert str(frame["income"].iloc[0]) not in rendered  # no cell values


def test_train_regressor_and_version_pinning(
    client: TestClient, owner: dict[str, str], dataset: str
) -> None:
    version = client.get(f"{DATASETS}/{dataset}", headers=owner).json()["latest_version"]["id"]

    response = train(client, owner, dataset, REGRESSION, version_id=version)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["version_id"] == version
    assert set(body["evaluation"]["test_metrics"]) == {"mae", "mse", "rmse", "r2"}
    assert body["evaluation"]["baseline"]["strategy"] == "mean"


@pytest.mark.parametrize(
    ("plan", "code"),
    [
        ({**CLASSIFICATION, "feature_columns": ["no_such_column"]}, "INVALID_ML_PLAN"),
        ({**CLASSIFICATION, "target_column": "../../etc/passwd"}, "INVALID_ML_PLAN"),
        ({**CLASSIFICATION, "model_families": ["sklearn.svm.SVC"]}, "VALIDATION_ERROR"),
        ({**CLASSIFICATION, "hyperparameters": {"n_estimators": 10**9}}, "VALIDATION_ERROR"),
        ({**CLASSIFICATION, "task_type": "clustering"}, "VALIDATION_ERROR"),
        ({**CLASSIFICATION, "split": {"test_size": 0.9}}, "VALIDATION_ERROR"),
    ],
)
def test_invalid_plans(
    client: TestClient, owner: dict[str, str], dataset: str, plan: dict[str, Any], code: str
) -> None:
    response = train(client, owner, dataset, plan)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == code


def test_request_body_is_strict(client: TestClient, owner: dict[str, str], dataset: str) -> None:
    response = client.post(
        f"{DATASETS}/{dataset}/models",
        headers=owner,
        json={"plan": CLASSIFICATION, "owner_id": str(uuid.uuid4())},
    )

    assert response.status_code == 422


def test_data_that_cannot_support_the_task(client: TestClient, owner: dict[str, str]) -> None:
    frame = synthetic_frame().assign(label="yes")
    dataset = upload(client, owner, frame.to_csv(index=False).encode(), filename="one.csv")

    response = train(client, owner, dataset.json()["dataset"]["id"], CLASSIFICATION)

    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"INVALID_ML_PLAN", "ML_SINGLE_CLASS"}


def test_row_limit(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, tracker: FakeTracker
) -> None:
    settings = ml_settings.model_copy(update={"ml_max_rows": 100})
    with _client(settings, database, storage, ml_tracker=tracker) as client:
        headers = register_and_login(client, "limits@example.com")
        dataset = upload(client, headers, synthetic_csv(), filename="big.csv").json()["dataset"][
            "id"
        ]
        response = train(client, headers, dataset, CLASSIFICATION)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "ML_TOO_MANY_ROWS"
    assert tracker.requests == []


def test_tracking_not_configured(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    with _client(ml_settings, database, storage) as client:
        assert client.app.state.ml_tracker is None
        headers = register_and_login(client, "nomlflow@example.com")
        dataset = upload(client, headers, synthetic_csv(), filename="d.csv").json()["dataset"]["id"]
        response = train(client, headers, dataset, CLASSIFICATION)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ML_TRACKING_NOT_CONFIGURED"


def test_tracking_failure_stores_no_model(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    with _client(ml_settings, database, storage, ml_tracker=FakeTracker(fail_log=True)) as client:
        headers = register_and_login(client, "down@example.com")
        dataset = upload(client, headers, synthetic_csv(), filename="d.csv").json()["dataset"]["id"]
        response = train(client, headers, dataset, CLASSIFICATION)
        listed = client.get("/api/v1/models", headers=headers).json()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ML_TRACKING_UNAVAILABLE"
    assert listed["total"] == 0


# --- reading models -----------------------------------------------------------------------------


def test_get_and_list_models(
    client: TestClient, owner: dict[str, str], model: dict[str, Any]
) -> None:
    detail = client.get(f"/api/v1/models/{model['model_id']}", headers=owner)
    listed = client.get("/api/v1/models", headers=owner, params={"limit": 1})

    assert detail.status_code == 200
    info = detail.json()
    assert info["tracking"] == model["tracking"]
    assert [f["name"] for f in info["feature_schema"]] == FEATURES
    assert [f["kind"] for f in info["feature_schema"]] == [
        "numeric",
        "numeric",
        "categorical",
        "categorical",
    ]
    assert info["class_labels"] == ["no", "yes"]
    assert info["evaluation"] == model["evaluation"]
    assert (listed.json()["total"], len(listed.json()["items"])) == (1, 1)


def test_model_rows_are_immutable(model: dict[str, Any], database: Database) -> None:
    with pytest.raises(DBAPIError), database.engine.begin() as connection:
        connection.execute(
            text("UPDATE ml_models SET owner_id = gen_random_uuid() WHERE id = :id"),
            {"id": model["model_id"]},
        )


# --- inference ---------------------------------------------------------------------------------


def test_predictions_are_structured_and_deterministic(
    client: TestClient, owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker
) -> None:
    rows = [
        ROW,
        {**ROW, "age": None, "segment": None, "active": None},
        {**ROW, "segment": "unseen"},
    ]

    first = predict(client, owner, model["model_id"], rows)
    second = predict(client, owner, model["model_id"], rows)

    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["task_type"], body["target_column"]) == ("classification", "label")
    assert body["model_family"] == model["evaluation"]["selected_family"]
    for prediction in body["predictions"]:
        assert prediction["prediction"] in {"yes", "no"}
        assert sum(prediction["probabilities"].values()) == pytest.approx(1.0, abs=1e-5)
    assert second.json() == body
    assert tracker.downloads == 1  # verified once, then served from the in-process cache


def test_regression_predictions(client: TestClient, owner: dict[str, str], dataset: str) -> None:
    trained = train(client, owner, dataset, REGRESSION).json()

    response = predict(client, owner, trained["model_id"], [ROW])

    assert response.status_code == 200
    [prediction] = response.json()["predictions"]
    assert isinstance(prediction["prediction"], float)
    assert prediction["probabilities"] is None


@pytest.mark.parametrize(
    ("rows", "codes"),
    [
        ([{k: v for k, v in ROW.items() if k != "age"}], {"missing_feature"}),
        ([{**ROW, "label": "yes"}], {"unknown_feature"}),
        ([{**ROW, "income": "90000"}], {"invalid_value_type"}),
        ([{**ROW, "active": "true"}], {"invalid_value_type"}),
        ([{**ROW, "segment": 3}], {"invalid_value_type"}),
        ([{**ROW, "age": True}], {"invalid_value_type"}),
        ([ROW] * 6, {"too_many_rows"}),
    ],
)
def test_prediction_input_must_match_the_feature_schema(
    client: TestClient,
    owner: dict[str, str],
    model: dict[str, Any],
    rows: list[dict[str, Any]],
    codes: set[str],
) -> None:
    response = predict(client, owner, model["model_id"], rows)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "INVALID_PREDICTION_INPUT"
    assert {issue["code"] for issue in error["details"]} == codes


def test_prediction_request_is_strict(
    client: TestClient, owner: dict[str, str], model: dict[str, Any]
) -> None:
    empty = predict(client, owner, model["model_id"], [])
    nested = client.post(
        f"/api/v1/models/{model['model_id']}/predictions",
        headers=owner,
        json={"rows": [{"age": {"__class__": "os.system"}}]},
    )

    assert empty.status_code == 422
    assert nested.status_code == 422


def test_tampered_artifact_is_refused(
    client: TestClient, owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker
) -> None:
    artifact = tracker.artifact_dir(model["tracking"]["run_id"]) / MODEL_FILE
    artifact.write_bytes(artifact.read_bytes()[:-10] + b"0123456789")

    response = predict(client, owner, model["model_id"], [ROW])

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "MODEL_ARTIFACT_INTEGRITY"


def test_artifact_download_failure(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    tracker = FakeTracker(fail_download=True)
    with _client(ml_settings, database, storage, ml_tracker=tracker) as client:
        headers = register_and_login(client, "nodownload@example.com")
        dataset = upload(client, headers, synthetic_csv(), filename="d.csv").json()["dataset"]["id"]
        trained = train(client, headers, dataset, REGRESSION).json()
        response = predict(client, headers, trained["model_id"], [ROW])

    assert response.status_code == 503


# --- ownership ---------------------------------------------------------------------------------


def test_other_users_cannot_train_read_or_use_models(
    client: TestClient, owner: dict[str, str], dataset: str, model: dict[str, Any]
) -> None:
    intruder = register_and_login(client, "ml-intruder@example.com")

    trained = train(client, intruder, dataset, CLASSIFICATION)
    read = client.get(f"/api/v1/models/{model['model_id']}", headers=intruder)
    used = predict(client, intruder, model["model_id"], [ROW])
    listed = client.get("/api/v1/models", headers=intruder).json()

    assert (trained.status_code, trained.json()["error"]["code"]) == (404, "DATASET_NOT_FOUND")
    assert (read.status_code, read.json()["error"]["code"]) == (404, "MODEL_NOT_FOUND")
    assert read.json()["error"]["details"] is None
    assert used.status_code == 404
    assert listed == {"items": [], "total": 0, "limit": 20, "offset": 0}


def test_unknown_model_and_authentication(client: TestClient, owner: dict[str, str]) -> None:
    assert client.get(f"/api/v1/models/{uuid.uuid4()}", headers=owner).status_code == 404
    assert client.get("/api/v1/models").status_code == 401
    assert (
        client.post(f"/api/v1/models/{uuid.uuid4()}/predictions", json={"rows": [ROW]}).status_code
        == 401
    )


# --- the ML route of the agent workflow over HTTP (an ml job) -------------------------------


def test_workflow_ml_route(
    client: TestClient, owner: dict[str, str], sample_data_dir: Path
) -> None:
    churn = upload(
        client, owner, (sample_data_dir / "churn.csv").read_bytes(), filename="churn.csv"
    )
    dataset = churn.json()["dataset"]["id"]

    job_result = ask(client, owner, dataset, "Predict churn", job_type="ml")

    body = succeeded(job_result)
    assert (body["intent"], body["route"], body["status"]) == ("ml", "ml", "succeeded")
    assert [s["node"] for s in body["steps"]] == [
        "orchestrator", "dataset_context", "ml_planner", "ml_validator", "ml_trainer",
        "visualization_planner", "report_preparation", "report_narrative", "complete",
    ]  # fmt: skip
    assert body["ml_plan"]["target_column"] == "churned"
    assert body["ml_result"]["evaluation"]["selected_family"] in {
        "logistic_regression", "random_forest_classifier", "hist_gradient_boosting_classifier",
    }  # fmt: skip
    assert body["visualization_spec"]["chart_type"] == "heatmap"
    report = body["report_data"]
    assert report["kind"] == "ml"
    assert report["provenance"]["engine"] == "scikit-learn"
    assert report["provenance"]["mlflow_run_id"] == body["ml_result"]["tracking"]["run_id"]
    assert report["narrative"]["grounding"] == "passed"
    assert [c["task"] for c in body["llm_calls"]] == ["route", "ml_plan", "report"]
    detail = client.get(f"/api/v1/models/{body['ml_result']['model_id']}", headers=owner)
    assert detail.status_code == 200
    # the job keeps safe references to what training produced
    job = job_result["job"]
    assert job["model_id"] == body["ml_result"]["model_id"]
    assert job["mlflow_run_id"] == body["ml_result"]["tracking"]["run_id"]


# --- service edge cases ----------------------------------------------------------------------


def test_unreadable_parquet_is_a_safe_error(
    client: TestClient, owner: dict[str, str], dataset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk detail /var/lib/secret")

    monkeypatch.setattr("pyarrow.parquet.read_table", broken)

    response = train(client, owner, dataset, CLASSIFICATION)

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "DATASET_DATA_UNAVAILABLE"
    assert "secret" not in response.text


def test_model_cache_capacity_comes_from_settings(
    ml_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    client: TestClient,
    owner: dict[str, str],
    dataset: str,
    tracker: FakeTracker,
) -> None:
    from app.services.ml import service as ml_service

    first = train(client, owner, dataset, REGRESSION).json()["model_id"]
    second = train(client, owner, dataset, REGRESSION).json()["model_id"]
    ml_service.clear_model_cache()
    one_slot = ml_settings.model_copy(update={"ml_model_cache_size": 1})

    with _client(one_slot, database, storage, ml_tracker=tracker) as small:
        for model_id in (first, second, first):
            assert predict(small, owner, model_id, [ROW]).status_code == 200
        assert tracker.downloads == 3  # the first model was evicted by the second
        ml_service.clear_model_cache()
        assert predict(small, owner, second, [ROW]).status_code == 200
        assert tracker.downloads == 4


def test_a_load_is_logged_with_its_duration_and_a_cached_model_is_not_loaded(
    ml_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    client: TestClient,
    owner: dict[str, str],
    model: dict[str, Any],
    tracker: FakeTracker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.services.ml import service as ml_service

    ml_service.clear_model_cache()
    with _client(ml_settings, database, storage, ml_tracker=tracker) as fresh:
        caplog.clear()
        assert predict(fresh, owner, model["model_id"], [ROW]).status_code == 200
        assert predict(fresh, owner, model["model_id"], [ROW]).status_code == 200  # from the cache

    loads = [r for r in caplog.records if r.getMessage() == "ml_model_loaded"]
    assert len(loads) == 1
    assert loads[0].model_id == model["model_id"]  # type: ignore[attr-defined]
    assert loads[0].load_seconds >= 0  # type: ignore[attr-defined]


def test_model_cache_can_be_switched_off(
    ml_settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    client: TestClient,
    owner: dict[str, str],
    model: dict[str, Any],
    tracker: FakeTracker,
) -> None:
    from app.services.ml import service as ml_service

    ml_service.clear_model_cache()
    no_cache = ml_settings.model_copy(update={"ml_model_cache_size": 0})

    with _client(no_cache, database, storage, ml_tracker=tracker) as uncached:
        responses = [predict(uncached, owner, model["model_id"], [ROW]) for _ in range(3)]

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert len({str(response.json()["predictions"]) for response in responses}) == 1
    assert tracker.downloads == 3  # loaded and hash-verified on every request
    assert not ml_service._model_cache  # nothing was kept


class _GatedTracker:
    """Holds every model download until released, and counts the downloads started."""

    def __init__(self, inner: FakeTracker) -> None:
        self.inner = inner
        self.release = threading.Event()
        self.started = 0
        self.running = self.most_at_once = 0
        self._lock = threading.Lock()

    def download_model(self, run_id: str, destination: Path) -> Path:
        with self._lock:
            self.started += 1
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        try:
            assert self.release.wait(10), "the test never released the download"
            return self.inner.download_model(run_id, destination)
        finally:
            with self._lock:
                self.running -= 1

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class _CountingEvent(threading.Event):
    """An event that counts the requests waiting on it (a model load's waiters)."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = 0
        self._count_lock = threading.Lock()

    def wait(self, timeout: float | None = None) -> bool:
        with self._count_lock:
            self.waiting += 1
        return super().wait(timeout)


def _counted_loads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every model load from now on, with a count of the requests waiting for it."""
    from app.services.ml import service as ml_service

    loads: list[Any] = []

    class CountedLoad(ml_service._Load):
        def __init__(self) -> None:
            super().__init__()
            self.done = _CountingEvent()
            loads.append(self)

    monkeypatch.setattr(ml_service, "_Load", CountedLoad)
    return loads


def _start_predictions(
    database: Database, storage: S3ObjectStorage, settings: Settings, tracker: _GatedTracker,
    owner_id: uuid.UUID, model_ids: list[str], results: list[Any], offset: int = 0,
) -> list[threading.Thread]:  # fmt: skip
    from app.services.ml.service import MLService

    def run(index: int) -> None:
        try:
            with database.session() as session:
                service = MLService(session, storage, settings, tracker=tracker)
                result = service.predict(owner_id, uuid.UUID(model_ids[index]), [ROW])
                results[offset + index] = [p.model_dump() for p in result.predictions]
        except Exception as exc:  # collected: the assertions decide
            results[offset + index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(model_ids))]
    for thread in threads:
        thread.start()
    return threads


def _predict_concurrently(
    database: Database, storage: S3ObjectStorage, settings: Settings, tracker: _GatedTracker,
    owner_id: uuid.UUID, model_ids: list[str], monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:  # fmt: skip
    """All requests at once. The downloads are released only once every other request for a
    model being downloaded waits for it: counted, not slept for."""
    loads = _counted_loads(monkeypatch)
    results: list[Any] = [None] * len(model_ids)
    threads = _start_predictions(database, storage, settings, tracker, owner_id, model_ids, results)
    models = len(set(model_ids))

    def all_waiting() -> bool:
        waiting = sum(load.done.waiting for load in loads)
        return tracker.started == models and waiting == len(model_ids) - models

    assert wait_until(all_waiting, 20), (tracker.started, [load.done.waiting for load in loads])
    tracker.release.set()
    for thread in threads:
        thread.join(30)
    return results


def _owner_id(client: TestClient, owner: dict[str, str]) -> uuid.UUID:
    return uuid.UUID(client.get("/api/v1/auth/me", headers=owner).json()["id"])


@pytest.mark.parametrize("cache_size", [2, 0])
def test_concurrent_misses_share_one_download_and_check(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker, cache_size: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service

    ml_service.clear_model_cache()
    settings = ml_settings.model_copy(update={"ml_model_cache_size": cache_size})
    gated = _GatedTracker(tracker)

    results = _predict_concurrently(
        database, storage, settings, gated, _owner_id(client, owner), [model["model_id"]] * 6,
        monkeypatch,
    )  # fmt: skip

    assert not [r for r in results if isinstance(r, Exception)], results
    assert all(r == results[0] for r in results)
    assert tracker.downloads == 1  # one download and one integrity check for six requests
    assert not ml_service._loading  # nothing left in flight
    assert len(ml_service._model_cache) == (1 if cache_size else 0)


def test_a_failed_load_reaches_every_waiter_and_is_not_kept(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service
    from app.services.ml.errors import MLTrackingUnavailableError

    ml_service.clear_model_cache()
    tracker.fail_download = True
    owner_id = _owner_id(client, owner)

    failed = _predict_concurrently(
        database, storage, ml_settings, _GatedTracker(tracker), owner_id, [model["model_id"]] * 4,
        monkeypatch,
    )  # fmt: skip

    assert all(isinstance(r, MLTrackingUnavailableError) for r in failed), failed
    assert tracker.downloads == 1
    tracker.fail_download = False  # the store is back: the next request loads normally
    recovered = _predict_concurrently(
        database, storage, ml_settings, _GatedTracker(tracker), owner_id, [model["model_id"]],
        monkeypatch,
    )  # fmt: skip
    assert not isinstance(recovered[0], Exception)
    assert tracker.downloads == 2


def test_concurrent_loads_of_different_models_respect_the_capacity(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], dataset: str, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service

    ids = [train(client, owner, dataset, REGRESSION).json()["model_id"] for _ in range(3)]
    ml_service.clear_model_cache()
    # Three loads at once need three load places (the limit has its own test).
    one_slot = ml_settings.model_copy(update={"ml_model_cache_size": 1, "ml_max_model_loads": 3})

    results = _predict_concurrently(
        database, storage, one_slot, _GatedTracker(tracker), _owner_id(client, owner), ids * 2,
        monkeypatch,
    )  # fmt: skip

    assert not [r for r in results if isinstance(r, Exception)], results
    assert tracker.downloads == 3  # one per model, shared by its two requests
    assert len(ml_service._model_cache) == 1


def test_a_stuck_download_is_never_repeated_by_its_waiters(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service
    from app.services.ml.errors import MLTrackingUnavailableError

    ml_service.clear_model_cache()
    monkeypatch.setattr(ml_service.MLService, "_load_wait_seconds", lambda self: 0.5)
    loads = _counted_loads(monkeypatch)
    gated = _GatedTracker(tracker)  # the download hangs until the test releases it
    owner_id, model_id = _owner_id(client, owner), model["model_id"]
    results: list[Any] = [None] * 5

    stuck = _start_predictions(database, storage, ml_settings, gated, owner_id, [model_id], results)
    assert wait_until(lambda: gated.started == 1, 20)
    waiters = _start_predictions(
        database, storage, ml_settings, gated, owner_id, [model_id] * 2, results, offset=1
    )
    for thread in waiters:
        thread.join(10)

    # Past the download's own time bound its waiters answer 503 and download nothing.
    assert all(isinstance(r, MLTrackingUnavailableError) for r in results[1:3]), results
    assert results[1].status_code == 503
    assert gated.started == 1
    # The next request starts one new download in place of the stuck one; a request that
    # comes while it runs waits for it instead of starting a third.
    replacement = _start_predictions(
        database, storage, ml_settings, gated, owner_id, [model_id], results, offset=3
    )
    assert wait_until(lambda: gated.started == 2, 20)
    late = _start_predictions(
        database, storage, ml_settings, gated, owner_id, [model_id], results, offset=4
    )
    assert wait_until(lambda: loads[-1].done.waiting == 1, 20)
    gated.release.set()
    for thread in (*stuck, *replacement, *late):
        thread.join(30)

    assert gated.started == 2  # never more than one download at a time for this model
    assert all(isinstance(r, list) for r in (results[0], results[3], results[4])), results
    assert results[3] == results[4] == results[0]
    assert not ml_service._loading


def test_prediction_issue_list_is_bounded(
    client: TestClient, owner: dict[str, str], model: dict[str, Any]
) -> None:
    bad_row = {"x1": 1, "x2": 2, "x3": 3}  # 4 missing + 3 unknown features = 7 issues

    response = predict(client, owner, model["model_id"], [bad_row] * 4)

    assert response.status_code == 422
    assert len(response.json()["error"]["details"]) == 20


def test_model_loads_beyond_the_limit_wait_for_a_free_place(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], dataset: str, tracker: FakeTracker,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service

    ids = [train(client, owner, dataset, REGRESSION).json()["model_id"] for _ in range(3)]
    ml_service.clear_model_cache()
    settings = ml_settings.model_copy(update={"ml_max_model_loads": 2})
    assert ml_settings.ml_max_model_loads == 2  # the default
    gated = _GatedTracker(tracker)
    results: list[Any] = [None] * 3

    threads = _start_predictions(
        database, storage, settings, gated, _owner_id(client, owner), ids, results
    )
    assert wait_until(lambda: gated.started == 2, 20)  # the third waits for a place
    gated.release.set()
    for thread in threads:
        thread.join(30)

    assert all(isinstance(r, list) for r in results), results
    assert gated.started == 3
    assert gated.most_at_once == 2  # never more loads at once than the limit
    assert ml_service._active_loads == 0


def test_stuck_loads_keep_their_places_and_no_further_replacement_starts(
    ml_settings: Settings, database: Database, storage: S3ObjectStorage, client: TestClient,
    owner: dict[str, str], model: dict[str, Any], tracker: FakeTracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from app.services.ml import service as ml_service
    from app.services.ml.errors import MLTrackingUnavailableError

    ml_service.clear_model_cache()
    monkeypatch.setattr(ml_service.MLService, "_load_wait_seconds", lambda self: 0.5)
    loads = _counted_loads(monkeypatch)
    gated = _GatedTracker(tracker)  # every download hangs until the test releases them
    owner_id, model_id = _owner_id(client, owner), model["model_id"]
    results: list[Any] = [None] * 3

    first = _start_predictions(database, storage, ml_settings, gated, owner_id, [model_id], results)
    assert wait_until(lambda: gated.started == 1, 20)
    assert wait_until(lambda: time.monotonic() - loads[0].started > 0.5, 5)  # stuck
    second = _start_predictions(
        database, storage, ml_settings, gated, owner_id, [model_id], results, offset=1
    )  # a replacement, in the second place
    assert wait_until(lambda: gated.started == 2, 20)
    assert wait_until(lambda: time.monotonic() - loads[1].started > 0.5, 5)  # stuck too
    started = time.monotonic()
    third = _start_predictions(
        database, storage, ml_settings, gated, owner_id, [model_id], results, offset=2
    )
    for thread in third:
        thread.join(10)

    # Both places are held by stuck loads: no third download, a 503 within the bound.
    assert isinstance(results[2], MLTrackingUnavailableError), results
    assert time.monotonic() - started < 2
    assert gated.started == 2
    assert ml_service._active_loads == 2
    gated.release.set()
    for thread in (*first, *second):
        thread.join(30)

    # The stuck loads ended: each verified like any load, their places free, the model kept.
    assert all(isinstance(r, list) for r in results[:2]), results
    assert ml_service._active_loads == 0
    assert not ml_service._loading
    assert len(ml_service._model_cache) == 1
