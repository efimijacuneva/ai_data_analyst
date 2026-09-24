"""Create datasets and dataset_versions; make versions immutable.

Revision ID: 0003
Revises: 0002
Create Date: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Everything except the profiling fields is frozen once a version is created. The
# rule lives in the database, so no code path (including manual SQL) can rewrite
# the history an analysis or model was computed from.
IMMUTABLE_COLUMNS = (
    "id",
    "dataset_id",
    "version_number",
    "original_filename",
    "file_format",
    "content_type",
    "size_bytes",
    "sha256",
    "original_object_key",
    "parquet_object_key",
    "parquet_size_bytes",
    "row_count",
    "column_count",
    "column_schema",
    "created_at",
)


def upgrade() -> None:
    op.create_table(
        "datasets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_datasets_owner_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_datasets")),
    )
    op.create_index("ix_datasets_owner_id_created_at", "datasets", ["owner_id", "created_at"])

    op.create_table(
        "dataset_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("file_format", sa.String(length=10), nullable=False),
        sa.Column("content_type", sa.String(length=127), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("original_object_key", sa.String(length=512), nullable=False),
        sa.Column("parquet_object_key", sa.String(length=512), nullable=False),
        sa.Column("parquet_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("column_count", sa.Integer(), nullable=False),
        sa.Column("column_schema", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("profiling_status", sa.String(length=20), nullable=False),
        sa.Column("profile", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("profiling_error", sa.String(length=500), nullable=True),
        sa.Column("profiled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "file_format IN ('csv', 'xlsx')", name=op.f("ck_dataset_versions_file_format_allowed")
        ),
        sa.CheckConstraint(
            "profiling_status IN ('pending', 'completed', 'failed')",
            name=op.f("ck_dataset_versions_profiling_status_allowed"),
        ),
        sa.CheckConstraint(
            "char_length(sha256) = 64", name=op.f("ck_dataset_versions_sha256_length")
        ),
        sa.CheckConstraint(
            "row_count > 0 AND column_count > 0", name=op.f("ck_dataset_versions_shape_positive")
        ),
        sa.CheckConstraint("size_bytes > 0", name=op.f("ck_dataset_versions_size_positive")),
        sa.CheckConstraint(
            "version_number > 0", name=op.f("ck_dataset_versions_version_number_positive")
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name=op.f("fk_dataset_versions_dataset_id_datasets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dataset_versions")),
        sa.UniqueConstraint(
            "dataset_id",
            "version_number",
            name=op.f("uq_dataset_versions_dataset_id_version_number"),
        ),
    )

    changed = " OR ".join(f"NEW.{col} IS DISTINCT FROM OLD.{col}" for col in IMMUTABLE_COLUMNS)
    op.execute(
        f"""
        CREATE FUNCTION dataset_versions_immutable() RETURNS trigger AS $$
        BEGIN
            IF {changed} THEN
                RAISE EXCEPTION 'dataset_versions are immutable (only profiling fields may change)'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_dataset_versions_immutable
        BEFORE UPDATE ON dataset_versions
        FOR EACH ROW EXECUTE FUNCTION dataset_versions_immutable()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_dataset_versions_immutable ON dataset_versions")
    op.execute("DROP FUNCTION IF EXISTS dataset_versions_immutable()")
    op.drop_table("dataset_versions")
    op.drop_index("ix_datasets_owner_id_created_at", table_name="datasets")
    op.drop_table("datasets")
