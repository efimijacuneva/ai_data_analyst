"""Datasets and their immutable versions.

A dataset is a named container owned by one user. Each upload creates a new
DatasetVersion; versions are never modified afterwards (enforced by a database
trigger, see migration 0003) except for their profiling fields.
File contents live in object storage; rows hold keys, hashes and compact JSON.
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
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class Dataset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "datasets"
    __table_args__ = (Index("ix_datasets_owner_id_created_at", "owner_id", "created_at"),)

    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    versions: Mapped[list["DatasetVersion"]] = relationship(
        back_populates="dataset",
        order_by="DatasetVersion.version_number.desc()",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class DatasetVersion(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "dataset_versions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "version_number"),
        CheckConstraint("version_number > 0", name="version_number_positive"),
        CheckConstraint("file_format IN ('csv', 'xlsx')", name="file_format_allowed"),
        CheckConstraint("size_bytes > 0", name="size_positive"),
        CheckConstraint("char_length(sha256) = 64", name="sha256_length"),
        CheckConstraint("row_count > 0 AND column_count > 0", name="shape_positive"),
        CheckConstraint(
            "profiling_status IN ('pending', 'completed', 'failed')",
            name="profiling_status_allowed",
        ),
    )

    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)

    # Sanitised, display-only; never used to build paths or keys.
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_format: Mapped[str] = mapped_column(String(10), nullable=False)
    content_type: Mapped[str] = mapped_column(String(127), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)

    original_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    parquet_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    parquet_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)

    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    column_count: Mapped[int] = mapped_column(Integer, nullable=False)
    column_schema: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)

    # The only mutable part of a version (profiling may be re-run by a worker later).
    profiling_status: Mapped[str] = mapped_column(String(20), nullable=False)
    profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    profiling_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    profiled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    dataset: Mapped[Dataset] = relationship(back_populates="versions")

    @property
    def columns(self) -> list[dict[str, Any]]:
        """Read-only view of the column schema (the name API schemas use)."""
        return self.column_schema
