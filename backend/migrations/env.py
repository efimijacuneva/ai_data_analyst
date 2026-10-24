"""Alembic migration environment."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, engine_from_config, pool, text

import app.db.models  # noqa: F401 - registers every model on Base.metadata
from app.core.config import get_settings
from app.db.base import Base

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
# The production application role (docs/database.md); absent in development and tests.
APPLICATION_ROLE = "ada_app"


def _database_url() -> str:
    # An explicitly configured URL (tests) wins over application settings; there, the
    # schema owner's MIGRATION_DATABASE_URL wins over the application's DATABASE_URL.
    return config.get_main_option("sqlalchemy.url") or get_settings().migrations_database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        {"sqlalchemy.url": _database_url()},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
            _protect_migration_history(connection)


def _protect_migration_history(connection: Connection) -> None:
    """The application role may read the migration version but not change it.

    The migrator's default privileges give that role read and write access to every table
    it creates, the version table included; this takes the write access back after every
    run (in the same transaction), so no migration has to know about roles.
    """
    exists = connection.execute(
        text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": APPLICATION_ROLE}
    ).scalar()
    if exists:
        revoke = "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON alembic_version FROM"
        connection.execute(text(f"{revoke} {APPLICATION_ROLE}"))


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
