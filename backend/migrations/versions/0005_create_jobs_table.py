"""Create jobs (durable background-job state); one model per workflow run.

Revision ID: 0005
Revises: 0004
Create Date: 2026-09-26

A job row is the source of truth for an asynchronous workflow execution. The trigger
enforces what the application already does with conditional updates: only the allowed
status transitions, and no change to ownership or identity after creation. Terminal rows
are immutable. ml_models gets a partial unique index on workflow_id so a redelivered job
can never register a second model for the same workflow run.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version_id", sa.Uuid(), nullable=False),
        sa.Column("job_type", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("celery_task_id", sa.String(length=64), nullable=True),
        sa.Column("worker_hostname", sa.String(length=255), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("cancellation_requested", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message_safe", sa.String(length=500), nullable=True),
        sa.Column("result_reference", sa.String(length=512), nullable=True),
        sa.Column("model_id", sa.Uuid(), nullable=True),
        sa.Column("mlflow_run_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("job_type IN ('analysis', 'ml')", name=op.f("ck_jobs_job_type_allowed")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_jobs_status_allowed"),
        ),
        sa.CheckConstraint("retry_count >= 0", name=op.f("ck_jobs_retry_count_non_negative")),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed', 'cancelled')) = (completed_at IS NOT NULL)",
            name=op.f("ck_jobs_completed_at_iff_terminal"),
        ),
        sa.CheckConstraint(
            "status <> 'running' OR started_at IS NOT NULL",
            name=op.f("ck_jobs_running_has_started_at"),
        ),
        sa.CheckConstraint(
            "status <> 'succeeded' OR result_reference IS NOT NULL",
            name=op.f("ck_jobs_succeeded_has_result"),
        ),
        sa.CheckConstraint(
            "status <> 'failed' OR error_code IS NOT NULL",
            name=op.f("ck_jobs_failed_has_error"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name=op.f("fk_jobs_dataset_id_datasets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_version_id"],
            ["dataset_versions.id"],
            name=op.f("fk_jobs_dataset_version_id_dataset_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_jobs_owner_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
        sa.UniqueConstraint("workflow_id", name=op.f("uq_jobs_workflow_id")),
    )
    op.create_index("ix_jobs_owner_id_created_at", "jobs", ["owner_id", "created_at"])
    op.create_index("ix_jobs_status", "jobs", ["status"])
    op.create_index("ix_jobs_dataset_id", "jobs", ["dataset_id"])
    op.create_index("ix_jobs_celery_task_id", "jobs", ["celery_task_id"])
    op.execute(
        """
        CREATE FUNCTION jobs_guard() RETURNS trigger AS $$
        BEGIN
            IF OLD.status IN ('succeeded', 'failed', 'cancelled') THEN
                RAISE EXCEPTION 'finished jobs are immutable'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF NEW.owner_id IS DISTINCT FROM OLD.owner_id
                OR NEW.job_type IS DISTINCT FROM OLD.job_type
                OR NEW.dataset_id IS DISTINCT FROM OLD.dataset_id
                OR NEW.dataset_version_id IS DISTINCT FROM OLD.dataset_version_id
                OR NEW.workflow_id IS DISTINCT FROM OLD.workflow_id
                OR NEW.request_id IS DISTINCT FROM OLD.request_id
                OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'job ownership and identity are immutable'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'queued' AND NEW.status IN ('running', 'cancelled', 'failed'))
                OR (OLD.status = 'running'
                    AND NEW.status IN ('succeeded', 'failed', 'cancelled', 'queued'))
            ) THEN
                RAISE EXCEPTION 'invalid job status transition'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_jobs_guard
        BEFORE UPDATE ON jobs
        FOR EACH ROW EXECUTE FUNCTION jobs_guard()
        """
    )
    op.create_index(
        "uq_ml_models_workflow_id",
        "ml_models",
        ["workflow_id"],
        unique=True,
        postgresql_where=sa.text("workflow_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_ml_models_workflow_id", table_name="ml_models")
    op.execute("DROP TRIGGER IF EXISTS trg_jobs_guard ON jobs")
    op.execute("DROP FUNCTION IF EXISTS jobs_guard()")
    op.drop_index("ix_jobs_celery_task_id", table_name="jobs")
    op.drop_index("ix_jobs_dataset_id", table_name="jobs")
    op.drop_index("ix_jobs_status", table_name="jobs")
    op.drop_index("ix_jobs_owner_id_created_at", table_name="jobs")
    op.drop_table("jobs")
