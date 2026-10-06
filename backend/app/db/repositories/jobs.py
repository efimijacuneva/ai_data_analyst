"""Job persistence and the job state machine.

Reads for API use cases take ``owner_id`` (no unscoped lookup is reachable from a route).
The worker and the reconciler are trusted internal callers: they address a job by id
only, then act for the owner recorded on the row.

Every status change is one conditional UPDATE (``WHERE id = ... AND status IN ...``):
PostgreSQL row locking makes concurrent attempts serialise, and the loser's UPDATE
matches no row. That is what guarantees a single active executor per job. The allowed
transitions are checked here in Python and again by the ``jobs_guard`` trigger.
"""

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, case, func, select, update
from sqlalchemy.orm import Session

from app.db.models.job import (
    MAX_ERROR_MESSAGE_LENGTH,
    TERMINAL_STATUSES,
    Job,
    JobStatus,
    is_allowed_transition,
)

CANCELLED_CODE = "JOB_CANCELLED"
CANCELLED_MESSAGE = "The job was cancelled."


class InvalidJobTransitionError(ValueError):
    """A programming error: code asked for a transition the state machine forbids."""


def _check(sources: Collection[JobStatus], target: JobStatus) -> None:
    for source in sources:
        if not is_allowed_transition(source, target):
            raise InvalidJobTransitionError(f"{source} -> {target} is not an allowed transition")


def safe_message(message: str | None) -> str | None:
    return message[:MAX_ERROR_MESSAGE_LENGTH] if message else message


class JobRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    # --- owner-scoped reads (API) -------------------------------------------------------

    def get_owned(self, job_id: uuid.UUID, owner_id: uuid.UUID) -> Job | None:
        statement = select(Job).where(Job.id == job_id, Job.owner_id == owner_id)
        return self._session.scalars(statement).one_or_none()

    def list_owned(
        self,
        owner_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        status: JobStatus | None = None,
        dataset_id: uuid.UUID | None = None,
    ) -> Sequence[Job]:
        statement = (
            select(Job)
            .where(*self._owned_filters(owner_id, status, dataset_id))
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return self._session.scalars(statement).all()

    def count_owned(
        self,
        owner_id: uuid.UUID,
        *,
        status: JobStatus | None = None,
        dataset_id: uuid.UUID | None = None,
    ) -> int:
        statement = (
            select(func.count())
            .select_from(Job)
            .where(*self._owned_filters(owner_id, status, dataset_id))
        )
        return int(self._session.scalar(statement) or 0)

    def count_unfinished(self, owner_id: uuid.UUID) -> int:
        """The owner's queued and running jobs."""
        statement = (
            select(func.count())
            .select_from(Job)
            .where(
                Job.owner_id == owner_id,
                Job.status.in_([JobStatus.QUEUED.value, JobStatus.RUNNING.value]),
            )
        )
        return int(self._session.scalar(statement) or 0)

    @staticmethod
    def _owned_filters(
        owner_id: uuid.UUID, status: JobStatus | None, dataset_id: uuid.UUID | None
    ) -> list[ColumnElement[bool]]:
        filters: list[ColumnElement[bool]] = [Job.owner_id == owner_id]
        if status is not None:
            filters.append(Job.status == status.value)
        if dataset_id is not None:
            filters.append(Job.dataset_id == dataset_id)
        return filters

    def add(self, job: Job) -> None:
        self._session.add(job)
        self._session.flush()

    # --- internal reads (worker, reconciler) ----------------------------------------------

    def get_for_execution(self, job_id: uuid.UUID) -> Job | None:
        """Unscoped by design: only the worker calls this, with an id it received from
        the queue; it then acts strictly for ``job.owner_id``."""
        return self._session.get(Job, job_id, populate_existing=True)

    def cancellation_requested(self, job_id: uuid.UUID) -> bool:
        statement = select(Job.cancellation_requested).where(Job.id == job_id)
        return bool(self._session.scalar(statement))

    # --- transitions ---------------------------------------------------------------------

    def _transition(
        self,
        job_id: uuid.UUID,
        sources: Collection[JobStatus],
        target: JobStatus,
        values: Mapping[str, Any],
        *conditions: ColumnElement[bool],
    ) -> Job | None:
        _check(sources, target)
        statement = (
            update(Job)
            .where(Job.id == job_id, Job.status.in_([s.value for s in sources]), *conditions)
            .values(status=target.value, **values)
            .returning(Job)
        )
        return self._session.scalars(statement).one_or_none()

    def mark_enqueued(self, job_id: uuid.UUID, task_id: str) -> bool:
        """Record that the task message was published (no status change)."""
        statement = (
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.QUEUED.value)
            .values(celery_task_id=task_id, enqueued_at=func.now())
            .returning(Job.id)
        )
        return self._session.scalar(statement) is not None

    def mark_not_enqueued(self, job_id: uuid.UUID) -> bool:
        """The task message was lost (a retry could not be published): let reconciliation
        publish the queued job again."""
        statement = (
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.QUEUED.value)
            .values(enqueued_at=None)
            .returning(Job.id)
        )
        return self._session.scalar(statement) is not None

    def claim(
        self, job_id: uuid.UUID, *, task_id: str | None, worker: str | None, attempt: int
    ) -> Job | None:
        """queued -> running for exactly one caller; None for everyone else."""
        return self._transition(
            job_id,
            {JobStatus.QUEUED},
            JobStatus.RUNNING,
            {
                "started_at": func.now(),
                "celery_task_id": task_id,
                "worker_hostname": worker,
                "retry_count": func.greatest(Job.retry_count, attempt),
            },
            Job.cancellation_requested.is_(False),
        )

    def release_for_retry(self, job_id: uuid.UUID, *, retry_count: int) -> bool:
        """running -> queued after a transient failure; the retry claims it again."""
        released = self._transition(
            job_id,
            {JobStatus.RUNNING},
            JobStatus.QUEUED,
            {"started_at": None, "worker_hostname": None, "retry_count": retry_count},
            Job.cancellation_requested.is_(False),
        )
        return released is not None

    def succeed(
        self,
        job_id: uuid.UUID,
        *,
        result_reference: str,
        model_id: uuid.UUID | None,
        mlflow_run_id: str | None,
    ) -> JobStatus | None:
        """running -> succeeded, or -> cancelled if cancellation was requested meanwhile.

        One statement, so a concurrent cancel request is either seen here or refused
        (the job is no longer running): cancelled work is never reported as succeeded.
        """
        _check({JobStatus.RUNNING}, JobStatus.SUCCEEDED)
        _check({JobStatus.RUNNING}, JobStatus.CANCELLED)
        cancelled = Job.cancellation_requested.is_(True)
        statement = (
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.RUNNING.value)
            .values(
                status=case(
                    (cancelled, JobStatus.CANCELLED.value), else_=JobStatus.SUCCEEDED.value
                ),
                result_reference=case((cancelled, None), else_=result_reference),
                error_code=case((cancelled, CANCELLED_CODE), else_=None),
                error_message_safe=case((cancelled, CANCELLED_MESSAGE), else_=None),
                model_id=model_id,
                mlflow_run_id=mlflow_run_id,
                completed_at=func.now(),
            )
            .returning(Job.status)
        )
        status = self._session.scalar(statement)
        return JobStatus(status) if status is not None else None

    def fail(
        self,
        job_id: uuid.UUID,
        *,
        sources: Collection[JobStatus],
        code: str,
        message: str,
        result_reference: str | None = None,
        model_id: uuid.UUID | None = None,
        mlflow_run_id: str | None = None,
    ) -> bool:
        failed = self._transition(
            job_id,
            sources,
            JobStatus.FAILED,
            {
                "error_code": code,
                "error_message_safe": safe_message(message),
                "result_reference": result_reference,
                "model_id": model_id,
                "mlflow_run_id": mlflow_run_id,
                "completed_at": func.now(),
            },
        )
        return failed is not None

    def cancel(
        self,
        job_id: uuid.UUID,
        *,
        sources: Collection[JobStatus],
        model_id: uuid.UUID | None = None,
        mlflow_run_id: str | None = None,
    ) -> Job | None:
        return self._transition(
            job_id,
            sources,
            JobStatus.CANCELLED,
            {
                "cancellation_requested": True,
                "error_code": CANCELLED_CODE,
                "error_message_safe": CANCELLED_MESSAGE,
                "model_id": model_id,
                "mlflow_run_id": mlflow_run_id,
                "completed_at": func.now(),
            },
        )

    def request_cancellation(self, job_id: uuid.UUID, owner_id: uuid.UUID) -> Job | None:
        """Flag a running job; the worker stops at its next workflow step."""
        statement = (
            update(Job)
            .where(
                Job.id == job_id,
                Job.owner_id == owner_id,
                Job.status == JobStatus.RUNNING.value,
            )
            .values(cancellation_requested=True)
            .returning(Job)
        )
        return self._session.scalars(statement).one_or_none()

    # --- reconciliation queries -----------------------------------------------------------

    def running_started_before(self, cutoff: datetime, *, limit: int) -> list[uuid.UUID]:
        statement = (
            select(Job.id)
            .where(Job.status == JobStatus.RUNNING.value, Job.started_at < cutoff)
            .order_by(Job.started_at)
            .limit(limit)
        )
        return list(self._session.scalars(statement))

    def running_on_worker(self, worker: str, *, limit: int) -> list[uuid.UUID]:
        statement = (
            select(Job.id)
            .where(Job.status == JobStatus.RUNNING.value, Job.worker_hostname == worker)
            .limit(limit)
        )
        return list(self._session.scalars(statement))

    def never_enqueued_before(self, cutoff: datetime, *, limit: int) -> Sequence[Job]:
        statement = (
            select(Job)
            .where(
                Job.status == JobStatus.QUEUED.value,
                Job.enqueued_at.is_(None),
                Job.updated_at < cutoff,
            )
            .order_by(Job.updated_at)
            .limit(limit)
        )
        return self._session.scalars(statement).all()

    def queued_before(self, cutoff: datetime, *, limit: int) -> list[uuid.UUID]:
        """Queued jobs whose last change (submission, publish, retry release) is older."""
        statement = (
            select(Job.id)
            .where(Job.status == JobStatus.QUEUED.value, Job.updated_at < cutoff)
            .order_by(Job.updated_at)
            .limit(limit)
        )
        return list(self._session.scalars(statement))


def is_terminal(status: str) -> bool:
    return JobStatus(status) in TERMINAL_STATUSES
