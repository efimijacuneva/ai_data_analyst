"""Real PostgreSQL: connectivity, readiness, and migration integrity."""

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from app.db.database import Database
from app.main import create_app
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


def test_ready_returns_200_with_reachable_database(migrated_database_url: str) -> None:
    app = create_app(make_settings(database_url=migrated_database_url))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}


def test_migrations_upgrade_downgrade_roundtrip(alembic_config: Config, database: Database) -> None:
    head = ScriptDirectory.from_config(alembic_config).get_current_head()

    command.upgrade(alembic_config, "head")
    assert "users" in _tables(database)
    with database.session() as session:
        assert session.execute(text("SELECT version_num FROM alembic_version")).scalar() == head

    command.downgrade(alembic_config, "base")
    assert "users" not in _tables(database)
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
