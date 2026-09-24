"""Shared fixtures.

API tests build an isolated app per test via the factory. Tests that need a real
database use ``test_database_url``, which points at a dedicated ``*_test``
database and fails loudly (instead of silently skipping) when not configured.

Isolation between database tests is done by truncating all application tables
before each test. (Wrapping each test in a rolled-back transaction does not work
here: the TestClient runs sync endpoints in a thread pool with their own
connections.)
"""

import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.db.base import Base
from app.db.database import Database
from app.main import create_app

# Nothing listens on port 1; connections are refused immediately.
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://nobody:nothing@127.0.0.1:1/unreachable"
TEST_CORS_ORIGIN = "http://allowed.example"
# Throwaway value for tests only; real secrets live in .env / SSM.
TEST_JWT_SECRET = "test-only-jwt-secret-0123456789abcdefghijklmnopqrstuvwxyz"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "test",
        "log_format": "console",
        "log_level": "INFO",
        "database_url": UNREACHABLE_DATABASE_URL,
        "db_connect_timeout_seconds": 1,
        "api_cors_origins": [TEST_CORS_ORIGIN],
        "jwt_secret": TEST_JWT_SECRET,
    }
    values.update(overrides)
    return Settings.model_validate(values)


def make_alembic_config(database_url: str) -> Config:
    config = Config("alembic.ini")
    # "%" must be escaped for configparser (URL-encoded passwords contain it).
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    return config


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


# ---------------------------------------------------------------------------
# Real database
# ---------------------------------------------------------------------------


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
        # Tests truncate tables and downgrade migrations: never point them at real data.
        pytest.fail(f"Refusing to use non-test database {database_name!r}", pytrace=False)
    return url


@pytest.fixture(scope="session")
def migrated_database_url(test_database_url: str) -> str:
    command.upgrade(make_alembic_config(test_database_url), "head")
    return test_database_url


@pytest.fixture
def database(migrated_database_url: str) -> Iterator[Database]:
    db = Database(migrated_database_url, connect_timeout_seconds=3)
    tables = ", ".join(f'"{table.name}"' for table in reversed(Base.metadata.sorted_tables))
    with db.engine.begin() as connection:
        connection.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))
    yield db
    db.dispose()


@pytest.fixture
def db_settings(migrated_database_url: str) -> Settings:
    return make_settings(database_url=migrated_database_url)


@pytest.fixture
def db_client(db_settings: Settings, database: Database) -> Iterator[TestClient]:
    """Client for an app wired to the real (freshly truncated) test database."""
    with TestClient(create_app(db_settings, database)) as test_client:
        yield test_client
