from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import TEST_CORS_ORIGIN, make_settings

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")
# Production refuses static AWS keys (an IAM role is used there).
PRODUCTION: dict[str, Any] = {
    "app_env": "production",
    "aws_access_key_id": None,
    "aws_secret_access_key": None,
    # Production shares admission slots through the broker's Redis (nothing listens here;
    # no connection is made unless a heavy operation runs).
    "admission_store": "redis",
    "celery_broker_url": "redis://127.0.0.1:1/0",
}


def test_openapi_schema_documents_health_endpoints(client: TestClient) -> None:
    response = client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "AI Data Analyst Platform"
    assert {"/health", "/ready"} <= set(schema["paths"])
    assert "503" in schema["paths"]["/ready"]["get"]["responses"]
    assert "ErrorResponse" in schema["components"]["schemas"]


def test_swagger_ui_is_served(client: TestClient) -> None:
    response = client.get("/docs")

    assert response.status_code == 200
    assert "swagger-ui" in response.text.lower()


def test_cors_preflight_allows_configured_origin(client: TestClient) -> None:
    response = client.options(
        "/health",
        headers={"Origin": TEST_CORS_ORIGIN, "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == TEST_CORS_ORIGIN
    assert "X-Request-ID" in response.headers


def test_cors_rejects_unknown_origin(client: TestClient) -> None:
    response = client.get("/health", headers={"Origin": "http://evil.example"})

    assert response.status_code == 200  # CORS is enforced by the browser...
    assert "access-control-allow-origin" not in response.headers  # ...via this missing header


@pytest.mark.parametrize(
    ("overrides", "served"),
    [
        pytest.param({}, True, id="local: served"),
        pytest.param(PRODUCTION, False, id="production: off by default"),
        pytest.param({**PRODUCTION, "api_docs_enabled": True}, True, id="production: opted in"),
        pytest.param({"api_docs_enabled": False}, False, id="local: opted out"),
    ],
)
def test_api_documentation_is_off_in_production_by_default(
    overrides: dict[str, Any], served: bool
) -> None:
    with TestClient(create_app(make_settings(**overrides))) as client:
        statuses = {path: client.get(path).status_code for path in DOC_PATHS}
        health = client.get("/health").status_code

    assert statuses == dict.fromkeys(DOC_PATHS, 200 if served else 404)
    assert health == 200  # the API itself is unaffected


def test_an_empty_docs_setting_means_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_DOCS_ENABLED", "")

    assert make_settings().api_docs_enabled is None
