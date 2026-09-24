"""Request-body limits are enforced before the app buffers the body.

These run against an app with no reachable database: an oversized upload must be
refused before authentication or any other work happens.
"""

from collections.abc import Iterator

from fastapi.testclient import TestClient

from app.main import DEFAULT_BODY_LIMIT_BYTES, MULTIPART_OVERHEAD_BYTES, create_app
from tests.conftest import make_settings
from tests.factories import UPLOAD


def _client(max_upload_size_mb: int = 1) -> TestClient:
    return TestClient(create_app(make_settings(max_upload_size_mb=max_upload_size_mb)))


def _chunks(total: int, chunk: int = 64 * 1024) -> Iterator[bytes]:
    sent = 0
    while sent < total:
        size = min(chunk, total - sent)
        sent += size
        yield b"x" * size


def test_declared_oversized_upload_is_refused_immediately() -> None:
    limit = 1024 * 1024 + MULTIPART_OVERHEAD_BYTES

    response = _client().post(
        UPLOAD,
        content=b"x" * (limit + 1),
        headers={"Content-Type": "multipart/form-data; boundary=abc"},
    )

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "FILE_TOO_LARGE"
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_chunked_oversized_upload_is_cut_off_while_streaming() -> None:
    # No Content-Length: the limit can only be enforced by counting streamed bytes.
    response = _client().post(
        UPLOAD,
        content=_chunks(3 * 1024 * 1024),
        headers={"Content-Type": "multipart/form-data; boundary=abc"},
    )

    assert "content-length" not in {k.lower() for k in response.request.headers}
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"


def test_json_endpoints_have_a_small_body_limit() -> None:
    response = _client().post(
        "/api/v1/auth/login",
        content=b'{"email": "' + b"a" * (DEFAULT_BODY_LIMIT_BYTES + 10) + b'"}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_bodies_under_the_limit_pass_through() -> None:
    response = _client().post(
        "/api/v1/auth/login",
        json={"email": "not-an-email", "password": "x"},
    )

    assert response.status_code == 422  # reached validation: not blocked by the limit
