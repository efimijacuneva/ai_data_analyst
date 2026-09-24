"""Shared fixtures.

API tests build an isolated app per test via the factory. Tests that need a real
database use ``test_database_url``, which points at a dedicated ``*_test``
database and fails loudly (instead of silently skipping) when not configured.
"""

import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.main import create_app

# Nothing listens on port 1; connections are refused immediately.
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://nobody:nothing@127.0.0.1:1/unreachable"
TEST_CORS_ORIGIN = "http://allowed.example"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "test",
        "log_format": "console",
        "log_level": "INFO",
        "database_url": UNREACHABLE_DATABASE_URL,
        "db_connect_timeout_seconds": 1,
        "api_cors_origins": [TEST_CORS_ORIGIN],
    }
    values.update(overrides)
    return Settings.model_validate(values)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is not set. Run the suite inside Docker Compose "
            "(`make test` / `scripts/dev.ps1 test`) or deselect with -m 'not integration'.",
            pytrace=False,
        )
    database_name = make_url(url).database or ""
    if not database_name.endswith("_test"):
        # Migrations tests downgrade to an empty schema: never point them at real data.
        pytest.fail(f"Refusing to use non-test database {database_name!r}", pytrace=False)
    return url
