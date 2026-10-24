"""Shared fixtures.

API tests build an isolated app per test via the factory. Tests that need real
infrastructure use the dedicated test database (``*_test``) and test bucket
(``*-test``); both fail loudly (instead of silently skipping) when not configured,
and refuse any name that does not look like a test resource.

Isolation between database tests is done by truncating all application tables
before each test (wrapping tests in rolled-back transactions does not work here:
the TestClient runs sync endpoints in a thread pool with their own connections).
The test bucket is emptied before each storage test.
"""

import os
from collections.abc import Iterator
from pathlib import Path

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
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.job_fakes import InlineJobQueue

# Nothing listens on port 1; connections are refused immediately.
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://nobody:nothing@127.0.0.1:1/unreachable"
UNREACHABLE_S3_ENDPOINT = "http://127.0.0.1:1"
TEST_CORS_ORIGIN = "http://allowed.example"
# Throwaway values for tests only; real secrets live in .env / SSM.
TEST_JWT_SECRET = "test-only-jwt-secret-0123456789abcdefghijklmnopqrstuvwxyz"

# Infrastructure coordinates for integration tests, captured once at import time,
# before the isolation fixture below clears the environment for each test.
_INFRA_ENV = {
    name: os.environ.get(name)
    for name in (
        "TEST_DATABASE_URL",
        "TEST_S3_BUCKET",
        "S3_ENDPOINT_URL",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "SAMPLE_DATA_DIR",
        "TEST_REDIS_URL",
    )
}
# pydantic-settings reads the environment even in Settings.model_validate(), so every
# variable that maps to a Settings field is removed for the duration of each test.
_SETTINGS_ENV_VARS = [name.upper() for name in Settings.model_fields]


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "test",
        "log_format": "console",
        "log_level": "INFO",
        "database_url": UNREACHABLE_DATABASE_URL,
        "db_connect_timeout_seconds": 1,
        "api_cors_origins": [TEST_CORS_ORIGIN],
        "jwt_secret": TEST_JWT_SECRET,
        "aws_s3_bucket": "unit-test-bucket",
        "s3_endpoint_url": UNREACHABLE_S3_ENDPOINT,
        "aws_access_key_id": "unit-test-key",
        "aws_secret_access_key": "unit-test-secret",
        "s3_connect_timeout_seconds": 1,
        "s3_read_timeout_seconds": 5,
        "s3_max_attempts": 1,
        # One test process, no broker: slots in memory (tests that share slots through
        # Redis build their own store).
        "admission_store": "memory",
    }
    values.update(overrides)
    return Settings.model_validate(values)


def make_alembic_config(database_url: str) -> Config:
    config = Config("alembic.ini")
    # "%" must be escaped for configparser (URL-encoded passwords contain it).
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    return config


def _required_env(name: str) -> str:
    value = _INFRA_ENV.get(name)
    if not value:
        pytest.fail(
            f"{name} is not set. Run the suite inside Docker Compose "
            "(`make test` / `scripts/dev.ps1 test`) or deselect with -m 'not integration'.",
            pytrace=False,
        )
    return value


@pytest.fixture(autouse=True)
def _isolate_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests see only the settings they pass explicitly (deterministic on any machine)."""
    for name in _SETTINGS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _fresh_admission_slots() -> Iterator[None]:
    """Each test starts with every admission slot free (slots are per process)."""
    from app.core import admission

    admission._instances.clear()
    yield
    admission._instances.clear()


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
    url = _required_env("TEST_DATABASE_URL")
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


# ---------------------------------------------------------------------------
# Real object storage (local SeaweedFS)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def s3_test_settings() -> dict[str, object]:
    bucket = _required_env("TEST_S3_BUCKET")
    if not bucket.endswith("-test"):
        pytest.fail(f"Refusing to use non-test bucket {bucket!r}", pytrace=False)
    return {
        "aws_s3_bucket": bucket,
        "s3_endpoint_url": _required_env("S3_ENDPOINT_URL"),
        "aws_access_key_id": _required_env("AWS_ACCESS_KEY_ID"),
        "aws_secret_access_key": _required_env("AWS_SECRET_ACCESS_KEY"),
    }


@pytest.fixture
def storage(s3_test_settings: dict[str, object]) -> S3ObjectStorage:
    object_storage = S3ObjectStorage.from_settings(make_settings(**s3_test_settings))
    object_storage.ensure_bucket()
    object_storage.delete_prefix("datasets/")
    return object_storage


# ---------------------------------------------------------------------------
# App wired to real infrastructure
# ---------------------------------------------------------------------------


@pytest.fixture
def db_settings(migrated_database_url: str, s3_test_settings: dict[str, object]) -> Settings:
    return make_settings(database_url=migrated_database_url, **s3_test_settings)


@pytest.fixture
def db_client(db_settings: Settings, database: Database) -> Iterator[TestClient]:
    """Client for an app wired to the real (freshly truncated) test database."""
    with TestClient(create_app(db_settings, database)) as test_client:
        yield test_client


@pytest.fixture
def api_client(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> Iterator[TestClient]:
    """Client for an app wired to the real test database and the real test bucket.

    Background jobs run inline right after submission, through the real JobRunner (the
    test stand-in for Redis + a worker; see tests/job_fakes.py)."""
    queue = InlineJobQueue(JobRunner(database=database, storage=storage, settings=db_settings))
    with TestClient(create_app(db_settings, database, storage, job_queue=queue)) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def sample_data_dir() -> Path:
    """The deterministic sample datasets (mounted read-only by Compose)."""
    path = Path(_required_env("SAMPLE_DATA_DIR"))
    if not (path / "sales.csv").is_file():
        pytest.fail(f"Sample data not found in {path}", pytrace=False)
    return path
