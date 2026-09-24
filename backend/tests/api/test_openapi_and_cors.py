from fastapi.testclient import TestClient

from tests.conftest import TEST_CORS_ORIGIN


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
