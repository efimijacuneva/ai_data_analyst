"""The error contract: every failure uses the same shape and leaks nothing internal."""

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core.errors import NotFoundError

LEAKY_SECRET = "internal-secret-detail-123"


class _Credentials(BaseModel):
    email: str
    password: str
    age: int


@pytest.fixture
def app_with_test_routes(app: FastAPI) -> FastAPI:
    @app.get("/_test/boom")
    def boom() -> None:
        raise RuntimeError(LEAKY_SECRET)

    @app.get("/_test/missing")
    def missing() -> None:
        raise NotFoundError("Dataset not found.", code="DATASET_NOT_FOUND")

    @app.post("/_test/validate")
    def validate(body: _Credentials) -> dict[str, str]:
        return {"email": body.email}

    return app


@pytest.fixture
def test_client(app_with_test_routes: FastAPI) -> TestClient:
    return TestClient(app_with_test_routes)


def _assert_error_shape(body: dict[str, object], code: str) -> dict[str, object]:
    assert set(body) == {"error"}
    error = body["error"]
    assert isinstance(error, dict)
    assert set(error) == {"code", "message", "request_id", "details"}
    assert error["code"] == code
    return error


def test_unknown_route_returns_404_error_format(client: TestClient) -> None:
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    error = _assert_error_shape(response.json(), "NOT_FOUND")
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_wrong_method_returns_405_error_format(client: TestClient) -> None:
    response = client.post("/health")

    assert response.status_code == 405
    _assert_error_shape(response.json(), "METHOD_NOT_ALLOWED")


def test_app_error_maps_to_its_status_and_code(test_client: TestClient) -> None:
    response = test_client.get("/_test/missing")

    assert response.status_code == 404
    error = _assert_error_shape(response.json(), "DATASET_NOT_FOUND")
    assert error["message"] == "Dataset not found."


def test_validation_error_lists_fields_without_echoing_input(test_client: TestClient) -> None:
    response = test_client.post(
        "/_test/validate",
        json={"email": "user@example.com", "password": "Sup3r-Secret!", "age": "not-a-number"},
    )

    assert response.status_code == 422
    error = _assert_error_shape(response.json(), "VALIDATION_ERROR")
    details = error["details"]
    assert isinstance(details, list)
    assert len(details) == 1
    assert set(details[0]) == {"loc", "msg", "type"}  # no "input"/"ctx" echo
    assert details[0]["loc"] == ["body", "age"]
    assert details[0]["type"] == "int_parsing"
    assert "Sup3r-Secret!" not in response.text
    assert "not-a-number" not in response.text


def test_unhandled_exception_returns_generic_500_without_internals(
    test_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.request"):
        response = test_client.get("/_test/boom")

    assert response.status_code == 500
    error = _assert_error_shape(response.json(), "INTERNAL_ERROR")
    assert error["message"] == "An unexpected error occurred."
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert LEAKY_SECRET not in response.text
    assert "Traceback" not in response.text
    # ...but the full detail is logged for operators, tagged with the request id.
    logged = [r for r in caplog.records if r.getMessage() == "unhandled_exception"]
    assert len(logged) == 1
    assert logged[0].exc_info is not None
    assert LEAKY_SECRET in str(logged[0].exc_info[1])


def test_each_request_is_access_logged_with_duration(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app.request"):
        client.get("/health?token=should-not-be-logged")

    records = [r for r in caplog.records if r.getMessage() == "request_completed"]
    assert len(records) == 1
    record = records[0]
    assert record.__dict__["path"] == "/health"
    assert record.__dict__["status_code"] == 200
    assert record.__dict__["duration_ms"] >= 0
    # Only server-side records matter; the test's own HTTP client (httpx2) logs full URLs.
    server_records = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    assert server_records
    for server_record in server_records:
        logged = f"{server_record.getMessage()} {server_record.__dict__}"
        assert "should-not-be-logged" not in logged
