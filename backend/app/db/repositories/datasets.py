"""Dataset persistence. Every read takes ``owner_id``: there is deliberately no way
to load a dataset or version without saying whose it must be."""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.dataset import Dataset, DatasetVersion


class DatasetRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_owned(
        self, dataset_id: uuid.UUID, owner_id: uuid.UUID, *, for_update: bool = False
    ) -> Dataset | None:
        statement = select(Dataset).where(Dataset.id == dataset_id, Dataset.owner_id == owner_id)
        if for_update:
            # Serialises concurrent uploads of new versions to the same dataset.
            statement = statement.with_for_update()
        return self._session.scalars(statement).one_or_none()

    def list_owned(self, owner_id: uuid.UUID, *, limit: int, offset: int) -> Sequence[Dataset]:
        statement = (
            select(Dataset)
            .where(Dataset.owner_id == owner_id)
            .order_by(Dataset.created_at.desc(), Dataset.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return self._session.scalars(statement).all()

    def count_owned(self, owner_id: uuid.UUID) -> int:
        statement = select(func.count()).select_from(Dataset).where(Dataset.owner_id == owner_id)
        return int(self._session.scalar(statement) or 0)

    def latest_versions_owned(
        self, owner_id: uuid.UUID, dataset_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, DatasetVersion]:
        if not dataset_ids:
            return {}
        statement = (
            select(DatasetVersion)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(Dataset.owner_id == owner_id, DatasetVersion.dataset_id.in_(dataset_ids))
            .distinct(DatasetVersion.dataset_id)
            .order_by(DatasetVersion.dataset_id, DatasetVersion.version_number.desc())
        )
        return {version.dataset_id: version for version in self._session.scalars(statement)}

    def version_counts_owned(
        self, owner_id: uuid.UUID, dataset_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        if not dataset_ids:
            return {}
        statement = (
            select(DatasetVersion.dataset_id, func.count())
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(Dataset.owner_id == owner_id, DatasetVersion.dataset_id.in_(dataset_ids))
            .group_by(DatasetVersion.dataset_id)
        )
        return {row[0]: int(row[1]) for row in self._session.execute(statement)}

    def list_versions_owned(
        self, dataset_id: uuid.UUID, owner_id: uuid.UUID
    ) -> Sequence[DatasetVersion]:
        statement = (
            select(DatasetVersion)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(DatasetVersion.dataset_id == dataset_id, Dataset.owner_id == owner_id)
            .order_by(DatasetVersion.version_number.desc())
        )
        return self._session.scalars(statement).all()

    def get_version_owned(
        self, dataset_id: uuid.UUID, version_id: uuid.UUID, owner_id: uuid.UUID
    ) -> DatasetVersion | None:
        statement = (
            select(DatasetVersion)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(
                DatasetVersion.id == version_id,
                DatasetVersion.dataset_id == dataset_id,
                Dataset.owner_id == owner_id,
            )
        )
        return self._session.scalars(statement).one_or_none()

    def next_version_number(self, dataset: Dataset) -> int:
        """Call with the dataset row locked (``get_owned(..., for_update=True)``)."""
        statement = select(func.max(DatasetVersion.version_number)).where(
            DatasetVersion.dataset_id == dataset.id
        )
        return int(self._session.scalar(statement) or 0) + 1

    def add(self, dataset: Dataset) -> None:
        self._session.add(dataset)
        self._session.flush()

    def add_version(self, version: DatasetVersion) -> None:
        self._session.add(version)
        self._session.flush()

    def delete(self, dataset: Dataset) -> None:
        self._session.delete(dataset)
        self._session.flush()
