"""Background jobs: the durable record of one asynchronous workflow execution.

A job holds identifiers, lifecycle state and safe error metadata only. The question it
answers and the result it produced live in object storage (``result_reference``), never in
this table: no prompts, completions, dataset values or credentials are stored here.

The lifecycle is an explicit state machine (``TRANSITIONS``). Every change is a
conditional UPDATE in the repository, and a database trigger (migration 0005) refuses any
other transition and any change to ownership or identity columns.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin


class JobType(StrEnum):
    """What the user asked for. Each maps to exactly one internal Celery task."""

    ANALYSIS = "analysis"
    ML = "ml"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})

# The only allowed status changes. queued -> failed: a job that can never start (queue
# timeout, missing input). running -> queued: a bounded retry after a transient failure.
TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED, JobStatus.FAILED}),
    JobStatus.RUNNING: frozenset(
        {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.QUEUED}
    ),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

MAX_ERROR_MESSAGE_LENGTH = 500


def is_allowed_transition(current: JobStatus, target: JobStatus) -> bool:
    return target in TRANSITIONS[current]


def _in(column: str, values: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(v.value) for v in values)})"


class Job(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_owner_id_created_at", "owner_id", "created_at"),
        Index("ix_jobs_status", "status"),
        Index("ix_jobs_dataset_id", "dataset_id"),
        Index("ix_jobs_celery_task_id", "celery_task_id"),
        CheckConstraint(_in("job_type", JobType), name="job_type_allowed"),
        CheckConstraint(_in("status", JobStatus), name="status_allowed"),
        CheckConstraint("retry_count >= 0", name="retry_count_non_negative"),
        CheckConstraint(
            "(status IN ('succeeded', 'failed', 'cancelled')) = (completed_at IS NOT NULL)",
            name="completed_at_iff_terminal",
        ),
        CheckConstraint(
            "status <> 'running' OR started_at IS NOT NULL", name="running_has_started_at"
        ),
        CheckConstraint(
            "status <> 'succeeded' OR result_reference IS NOT NULL",
            name="succeeded_has_result",
        ),
        CheckConstraint("status <> 'failed' OR error_code IS NOT NULL", name="failed_has_error"),
    )

    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    # Pinned at submission (the latest version if none was requested), so a job always
    # runs against the data that existed when it was accepted.
    dataset_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False
    )
    job_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=JobStatus.QUEUED)
    # Generated once at submission and reused by every attempt: the Langfuse trace id is
    # derived from it and the MLflow run is tagged with it.
    workflow_id: Mapped[uuid.UUID] = mapped_column(nullable=False, unique=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    celery_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    worker_hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancellation_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message_safe: Mapped[str | None] = mapped_column(
        String(MAX_ERROR_MESSAGE_LENGTH), nullable=True
    )
    # Object key of the stored workflow outcome (never returned by the API).
    result_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # ML jobs: safe references to what training produced (no FK: models have their own
    # lifecycle and ml_models rows are immutable).
    model_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    mlflow_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
