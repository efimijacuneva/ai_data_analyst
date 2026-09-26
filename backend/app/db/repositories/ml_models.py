"""Trained-model persistence. Every read takes ``owner_id`` (no unscoped lookup exists)."""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.ml_model import MLModel


class MLModelRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_owned(self, model_id: uuid.UUID, owner_id: uuid.UUID) -> MLModel | None:
        statement = select(MLModel).where(MLModel.id == model_id, MLModel.owner_id == owner_id)
        return self._session.scalars(statement).one_or_none()

    def list_owned(self, owner_id: uuid.UUID, *, limit: int, offset: int) -> Sequence[MLModel]:
        statement = (
            select(MLModel)
            .where(MLModel.owner_id == owner_id)
            .order_by(MLModel.created_at.desc(), MLModel.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return self._session.scalars(statement).all()

    def count_owned(self, owner_id: uuid.UUID) -> int:
        statement = select(func.count()).select_from(MLModel).where(MLModel.owner_id == owner_id)
        return int(self._session.scalar(statement) or 0)

    def add(self, model: MLModel) -> None:
        self._session.add(model)
        self._session.flush()
