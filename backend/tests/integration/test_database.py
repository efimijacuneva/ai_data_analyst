"""Real PostgreSQL: connectivity, readiness, and migration integrity."""

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from app.core.config import Settings
from app.db.database import Database
from app.main import create_app
from app.services.storage.s3 import S3ObjectStorage
from tests.conftest import make_alembic_config, make_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def alembic_config(migrated_database_url: str) -> Config:
    return make_alembic_config(migrated_database_url)


def _tables(database: Database) -> set[str]:
    return set(inspect(database.engine).get_table_names())


def test_database_ping_succeeds(database: Database) -> None:
    database.ping()


def test_session_executes_queries(database: Database) -> None:
    with database.session() as session:
        assert session.execute(text("SELECT 1 + 1")).scalar_one() == 2


def test_ready_returns_200_when_database_and_storage_are_reachable(
    db_settings: Settings, database: Database, storage: S3ObjectStorage
) -> None:
    with TestClient(create_app(db_settings, database, storage)) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok", "storage": "ok"}}


def test_ready_reports_each_dependency_separately(migrated_database_url: str) -> None:
    # Real database, unreachable object storage.
    app = create_app(make_settings(database_url=migrated_database_url))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["details"] == {
        "checks": {"database": "ok", "storage": "unavailable"}
    }


def test_migrations_upgrade_downgrade_roundtrip(alembic_config: Config, database: Database) -> None:
    head = ScriptDirectory.from_config(alembic_config).get_current_head()

    command.upgrade(alembic_config, "head")
    assert {"users", "datasets", "dataset_versions"} <= _tables(database)
    with database.session() as session:
        assert session.execute(text("SELECT version_num FROM alembic_version")).scalar() == head

    command.downgrade(alembic_config, "base")
    assert not {"users", "datasets", "dataset_versions"} & _tables(database)
    with database.session() as session:
        assert session.execute(text("SELECT count(*) FROM alembic_version")).scalar() == 0

    # Leave the schema at head for the rest of the session.
    command.upgrade(alembic_config, "head")
    assert "users" in _tables(database)


def test_models_and_migrations_are_in_sync(alembic_config: Config) -> None:
    """Fails if a model changed without a matching migration (alembic check)."""
    command.upgrade(alembic_config, "head")

    command.check(alembic_config)


def test_single_migration_head(alembic_config: Config) -> None:
    assert len(ScriptDirectory.from_config(alembic_config).get_heads()) == 1
