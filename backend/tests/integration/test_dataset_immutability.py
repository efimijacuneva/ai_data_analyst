"""The database itself refuses to rewrite a dataset version (migration 0003 trigger)."""

import uuid

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError

from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.db.models.user import User

pytestmark = pytest.mark.integration


def _create_version(database: Database) -> uuid.UUID:
    with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x")
        session.add(user)
        session.flush()
        dataset = Dataset(owner_id=user.id, name="d")
        session.add(dataset)
        session.flush()
        version = DatasetVersion(
            dataset_id=dataset.id,
            version_number=1,
            original_filename="a.csv",
            file_format="csv",
            content_type="text/csv",
            size_bytes=10,
            sha256="0" * 64,
            original_object_key="datasets/x/versions/y/original/source.csv",
            parquet_object_key="datasets/x/versions/y/data.parquet",
            parquet_size_bytes=10,
            row_count=1,
            column_count=1,
            column_schema=[{"name": "a", "source_name": "a", "dtype": "int64"}],
            profiling_status="pending",
        )
        session.add(version)
        session.commit()
        return version.id


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("sha256", "1" * 64),
        ("original_object_key", "datasets/other/key"),
        ("parquet_object_key", "datasets/other/data.parquet"),
        ("row_count", 999),
        ("version_number", 2),
        ("column_schema", [{"name": "b", "source_name": "b", "dtype": "string"}]),
    ],
)
def test_immutable_columns_cannot_be_updated(
    database: Database, column: str, value: object
) -> None:
    version_id = _create_version(database)

    statement = (
        update(DatasetVersion).where(DatasetVersion.id == version_id).values({column: value})
    )
    with database.session() as session, pytest.raises(DBAPIError, match="immutable"):
        session.execute(statement)  # the BEFORE UPDATE trigger fires on execution


def test_raw_sql_updates_are_blocked_too(database: Database) -> None:
    version_id = _create_version(database)

    with database.engine.connect() as connection, pytest.raises(DBAPIError, match="immutable"):
        connection.execute(
            text("UPDATE dataset_versions SET size_bytes = 1 WHERE id = :id"), {"id": version_id}
        )


def test_profiling_fields_may_be_updated(database: Database) -> None:
    version_id = _create_version(database)

    with database.session() as session:
        session.execute(
            update(DatasetVersion)
            .where(DatasetVersion.id == version_id)
            .values(profiling_status="completed", profile={"row_count": 1})
        )
        session.commit()
        stored = session.get(DatasetVersion, version_id)
        assert stored is not None
        assert stored.profiling_status == "completed"


def test_deleting_a_dataset_cascades_to_versions(database: Database) -> None:
    version_id = _create_version(database)

    with database.session() as session:
        session.execute(text("DELETE FROM datasets"))
        session.commit()
        assert session.get(DatasetVersion, version_id) is None


def test_version_numbers_are_unique_per_dataset(database: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    version_id = _create_version(database)
    with database.session() as session:
        original = session.get(DatasetVersion, version_id)
        assert original is not None
        duplicate = DatasetVersion(
            dataset_id=original.dataset_id,
            version_number=original.version_number,
            original_filename="b.csv",
            file_format="csv",
            content_type="text/csv",
            size_bytes=1,
            sha256="2" * 64,
            original_object_key="k1",
            parquet_object_key="k2",
            parquet_size_bytes=1,
            row_count=1,
            column_count=1,
            column_schema=[],
            profiling_status="pending",
        )
        session.add(duplicate)
        with pytest.raises(IntegrityError, match="uq_dataset_versions_dataset_id_version_number"):
            session.commit()
