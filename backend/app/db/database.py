"""SQLAlchemy engine and session management.

A single ``Database`` object owns the engine and session factory. It is created
once per process (API app or Celery worker) and passed to whatever needs it,
which keeps tests free to substitute a different database.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings


class Database:
    def __init__(
        self,
        url: str,
        *,
        pool_size: int = 5,
        max_overflow: int = 10,
        connect_timeout_seconds: int = 5,
    ) -> None:
        # create_engine is lazy: no connection is opened until first use.
        self.engine: Engine = create_engine(
            url,
            pool_pre_ping=True,
            # Keep bound values (emails, password hashes, dataset values) out of
            # exception messages, which end up in logs.
            hide_parameters=True,
            pool_size=pool_size,
            max_overflow=max_overflow,
            connect_args={"connect_timeout": connect_timeout_seconds},
        )
        self.session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "Database":
        return cls(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            connect_timeout_seconds=settings.db_connect_timeout_seconds,
        )

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Session scope: rolls back on error, always closes. Callers commit explicitly."""
        session = self.session_factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def ping(self) -> None:
        """Raise if the database cannot execute a trivial query."""
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    def dispose(self) -> None:
        self.engine.dispose()
