"""Create ml_models (trained-model references); make its rows immutable.

Revision ID: 0004
Revises: 0003
Create Date: 2026-09-26

MLflow keeps the experiment record and the artifact; this table keeps ownership, the
dataset version, the feature schema and the artifact hash. A row describes a model
that was trained and must never be rewritten, so UPDATE is refused by a trigger.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ml_models",
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=True),
        sa.Column("plan_version", sa.String(length=20), nullable=False),
        sa.Column("task_type", sa.String(length=20), nullable=False),
        sa.Column("target_column", sa.String(length=256), nullable=False),
        sa.Column("model_family", sa.String(length=64), nullable=False),
        sa.Column("selection_metric", sa.String(length=32), nullable=False),
        sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("feature_schema", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("class_labels", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("test_metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("evaluation", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("mlflow_experiment_id", sa.String(length=64), nullable=False),
        sa.Column("mlflow_run_id", sa.String(length=64), nullable=False),
        sa.Column("artifact_sha256", sa.String(length=64), nullable=False),
        sa.Column("artifact_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("app_version", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "model_family IN ('logistic_regression', 'random_forest_classifier', "
            "'hist_gradient_boosting_classifier', 'linear_regression', "
            "'random_forest_regressor', 'hist_gradient_boosting_regressor')",
            name=op.f("ck_ml_models_model_family_allowed"),
        ),
        sa.CheckConstraint(
            "task_type IN ('classification', 'regression')",
            name=op.f("ck_ml_models_task_type_allowed"),
        ),
        sa.CheckConstraint(
            "artifact_size_bytes > 0", name=op.f("ck_ml_models_artifact_size_positive")
        ),
        sa.CheckConstraint(
            "char_length(artifact_sha256) = 64", name=op.f("ck_ml_models_artifact_sha256_length")
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name=op.f("fk_ml_models_dataset_id_datasets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_version_id"],
            ["dataset_versions.id"],
            name=op.f("fk_ml_models_dataset_version_id_dataset_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_ml_models_owner_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ml_models")),
        sa.UniqueConstraint("mlflow_run_id", name=op.f("uq_ml_models_mlflow_run_id")),
    )
    op.create_index(
        "ix_ml_models_owner_id_created_at", "ml_models", ["owner_id", "created_at"], unique=False
    )
    op.execute(
        """
        CREATE FUNCTION ml_models_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'ml_models rows are immutable'
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ml_models_immutable
        BEFORE UPDATE ON ml_models
        FOR EACH ROW EXECUTE FUNCTION ml_models_immutable()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ml_models_immutable ON ml_models")
    op.execute("DROP FUNCTION IF EXISTS ml_models_immutable()")
    op.drop_index("ix_ml_models_owner_id_created_at", table_name="ml_models")
    op.drop_table("ml_models")
