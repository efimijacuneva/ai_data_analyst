"""Trained models: the application's reference to an MLflow run, plus ownership.

MLflow owns the experiment record (params, metrics, artifacts). This table stores only
what the API needs without querying MLflow and what MLflow must not decide: the owner,
the exact dataset version, the feature schema inference is checked against, and the
SHA-256 of the model file that loading verifies. Binaries never live here.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin

TASK_TYPES = ("classification", "regression")
MODEL_FAMILIES = (
    "logistic_regression",
    "random_forest_classifier",
    "hist_gradient_boosting_classifier",
    "linear_regression",
    "random_forest_regressor",
    "hist_gradient_boosting_regressor",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class MLModel(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "ml_models"
    __table_args__ = (
        Index("ix_ml_models_owner_id_created_at", "owner_id", "created_at"),
        # At most one model per workflow run: a redelivered or retried job can never
        # register a second model for the same logical request.
        Index(
            "uq_ml_models_workflow_id",
            "workflow_id",
            unique=True,
            postgresql_where=text("workflow_id IS NOT NULL"),
        ),
        CheckConstraint(_in("task_type", TASK_TYPES), name="task_type_allowed"),
        CheckConstraint(_in("model_family", MODEL_FAMILIES), name="model_family_allowed"),
        CheckConstraint("char_length(artifact_sha256) = 64", name="artifact_sha256_length"),
        CheckConstraint("artifact_size_bytes > 0", name="artifact_size_positive"),
    )

    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    dataset_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)

    plan_version: Mapped[str] = mapped_column(String(20), nullable=False)
    task_type: Mapped[str] = mapped_column(String(20), nullable=False)
    target_column: Mapped[str] = mapped_column(String(256), nullable=False)
    model_family: Mapped[str] = mapped_column(String(64), nullable=False)
    selection_metric: Mapped[str] = mapped_column(String(32), nullable=False)
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    feature_schema: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    class_labels: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    test_metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    evaluation: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    mlflow_experiment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    mlflow_run_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    app_version: Mapped[str] = mapped_column(String(32), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
