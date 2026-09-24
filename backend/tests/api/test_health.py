import re

from fastapi.testclient import TestClient


def test_health_returns_ok_and_version(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.1.0"}


def test_ready_returns_503_in_error_format_when_dependencies_are_unreachable(
    client: TestClient,
) -> None:
    response = client.get("/ready")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["details"] == {"checks": {"database": "unavailable", "storage": "unavailable"}}
    assert error["request_id"] == response.headers["X-Request-ID"]
    # No driver/connection details leak to the client.
    assert "127.0.0.1" not in response.text
    assert "nobody" not in response.text


def test_generated_request_id_is_returned(client: TestClient) -> None:
    response = client.get("/health")

    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["X-Request-ID"])


def test_valid_incoming_request_id_is_echoed(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "client-req_42.a"})

    assert response.headers["X-Request-ID"] == "client-req_42.a"


def test_unsafe_incoming_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id;" + "x" * 80})

    request_id = response.headers["X-Request-ID"]
    assert request_id != "bad id;" + "x" * 80
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
