"""Background jobs: submission, owner-scoped reads, cancellation, results, recovery.

The HTTP request only creates and enqueues a job; a Celery worker executes it (see
app/workers/runner.py). Submission ordering, chosen so a failure never leaves a job that
cannot run:

  1. validate the dataset/version for this owner and pin the version
  2. store the question in object storage (it never enters the jobs table or the queue)
  3. insert the job (queued) and commit: from here the job is durable; respond 202
  4. right after the response: publish a task message carrying the job id only, then
     record the task id (``publish_job``; the broker never delays the request)

If step 4 fails (broker down, API crash) the job stays queued with ``enqueued_at`` unset;
reconciliation publishes it later (the job row is the outbox), and a job that cannot start
within JOB_QUEUE_TIMEOUT_SECONDS is failed, never left queued forever. Duplicate messages
are harmless: only one worker can claim a job.

Reconciliation is PostgreSQL-backed and runs when a worker starts, after every job a worker
finishes, whenever a job is read through the API, and on demand
(``python -m app.workers.reconcile``). No scheduler process is needed.
"""

import json
import logging
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError, ConflictError, NotFoundError, ServiceUnavailableError
from app.db.database import Database
from app.db.models.job import Job, JobStatus, JobType
from app.db.repositories.datasets import DatasetRepository
from app.db.repositories.jobs import JobRepository, is_terminal
from app.services.datasets import DatasetNotFoundError, DatasetVersionNotFoundError
from app.services.llm_usage import LLMUsageLimiter
from app.services.storage import keys
from app.services.storage.base import ObjectNotFoundError, ObjectStorage, StorageUnavailableError

logger = logging.getLogger(__name__)

MAX_QUESTION_LENGTH = 2000  # same bound as the workflow state
JSON_CONTENT_TYPE = "application/json"
# A job the API committed but could not publish is published by reconciliation after this.
ENQUEUE_GRACE_SECONDS = 30
# Slack after the hard limit before a running job is declared timed out.
RUNNING_GRACE_SECONDS = 60
RECONCILE_BATCH = 100

TIMED_OUT_CODE = "JOB_TIMED_OUT"
TIMED_OUT_MESSAGE = "The job exceeded its time limit."
WORKER_LOST_CODE = "JOB_WORKER_LOST"
WORKER_LOST_MESSAGE = "The worker running the job stopped before the job finished."
QUEUE_TIMEOUT_CODE = "JOB_QUEUE_TIMEOUT"
QUEUE_TIMEOUT_MESSAGE = "The job could not be started in time. Please submit it again."


# --- errors ---------------------------------------------------------------------------------


class JobNotFoundError(NotFoundError):
    code = "JOB_NOT_FOUND"
    message = "Job not found."


class JobQueueUnavailableError(ServiceUnavailableError):
    code = "JOB_QUEUE_UNAVAILABLE"
    message = "Background job processing is not available."


class MLJobsUnavailableError(ServiceUnavailableError):
    code = "ML_UNAVAILABLE"
    message = "The ML workflow is not configured on this server."


class JobNotFinishedError(ConflictError):
    code = "JOB_NOT_FINISHED"
    message = "The job has not finished yet."


class JobNotCancellableError(ConflictError):
    code = "JOB_NOT_CANCELLABLE"
    message = "The job has already finished and cannot be cancelled."


class TooManyActiveJobsError(AppError):
    status_code = HTTPStatus.TOO_MANY_REQUESTS
    code = "TOO_MANY_ACTIVE_JOBS"
    message = "Too many of your jobs are queued or running. Wait for one to finish."


class JobResultUnavailableError(ServiceUnavailableError):
    code = "JOB_RESULT_UNAVAILABLE"
    message = "The job's stored result could not be read."


# --- queue contract (implemented by app/workers/queue.py) -------------------------------------


class JobQueue(Protocol):
    def enqueue(self, job_type: JobType, job_id: uuid.UUID) -> str:
        """Publish the job's task (job id only) and return the task id.

        Raise ``JobQueueUnavailableError`` if the message could not be published.
        """
        ...


# --- stored documents --------------------------------------------------------------------------


class JobRequestDocument(BaseModel):
    """The job's input, kept in object storage next to the dataset."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)


def store_document(storage: ObjectStorage, key: str, document: BaseModel) -> None:
    with tempfile.TemporaryDirectory(prefix="job-doc-") as directory:
        path = Path(directory) / "document.json"
        path.write_text(document.model_dump_json(), encoding="utf-8")
        storage.put_file(key, path, content_type=JSON_CONTENT_TYPE)


def load_document(storage: ObjectStorage, key: str) -> Any:
    """Raise ``ObjectNotFoundError`` / ``StorageUnavailableError`` like the storage."""
    with tempfile.TemporaryDirectory(prefix="job-doc-") as directory:
        path = Path(directory) / "document.json"
        storage.download_file(key, path)
        return json.loads(path.read_text(encoding="utf-8"))


def remove_object(storage: ObjectStorage, key: str) -> None:
    try:
        storage.delete(key)
    except StorageUnavailableError:
        logger.warning("orphaned_objects", extra={"prefix": key})


# --- reconciliation rules (shared by the API and the worker) ---------------------------------


Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class ReconcileReport:
    published: int = 0
    timed_out: int = 0
    expired: int = 0
    worker_lost: int = 0


def publish(session: Session, queue: JobQueue | None, job: Job) -> bool:
    """Publish ``job``'s task and record it; False (job stays queued) if the broker fails."""
    if queue is None:
        return False
    try:
        task_id = queue.enqueue(JobType(job.job_type), job.id)
    except JobQueueUnavailableError:
        logger.warning("job_enqueue_failed", extra={"job_id": str(job.id)})
        return False
    JobRepository(session).mark_enqueued(job.id, task_id)
    session.commit()
    logger.info(
        "job_enqueued",
        extra={"job_id": str(job.id), "job_type": job.job_type, "celery_task_id": task_id},
    )
    return True


def publish_job(database: Database, queue: JobQueue | None, job_id: uuid.UUID) -> None:
    """Publish a newly committed job after the HTTP response (a background task). Any
    failure leaves the job queued for reconciliation; nothing is raised."""
    try:
        with database.session() as session:
            job = JobRepository(session).get_for_execution(job_id)
            if job is not None and job.status == JobStatus.QUEUED and job.enqueued_at is None:
                publish(session, queue, job)
    except Exception as exc:  # e.g. the database is briefly unreachable
        logger.warning(
            "job_enqueue_failed",
            extra={"job_id": str(job_id), "error_type": type(exc).__name__},
        )


class JobReconciler:
    """Brings jobs whose worker or message was lost to a truthful state."""

    def __init__(self, settings: Settings, queue: JobQueue | None, clock: Clock = utc_now) -> None:
        self._settings = settings
        self._queue = queue
        self._clock = clock

    def _running_cutoff(self) -> datetime:
        limit = self._settings.celery_task_time_limit + RUNNING_GRACE_SECONDS
        return self._clock() - timedelta(seconds=limit)

    def _queue_cutoff(self) -> datetime:
        return self._clock() - timedelta(seconds=self._settings.job_queue_timeout_seconds)

    def _enqueue_cutoff(self) -> datetime:
        return self._clock() - timedelta(seconds=ENQUEUE_GRACE_SECONDS)

    def reconcile_job(self, session: Session, job: Job) -> Job:
        """Apply the rules to one job (API reads). Returns the current row."""
        repo = JobRepository(session)
        changed = False
        if job.status == JobStatus.RUNNING and _before(job.started_at, self._running_cutoff()):
            changed = self._time_out(repo, job.id)
        elif job.status == JobStatus.QUEUED and job.updated_at < self._queue_cutoff():
            changed = self._expire(repo, job.id)
        elif (
            job.status == JobStatus.QUEUED
            and job.enqueued_at is None
            and job.updated_at < self._enqueue_cutoff()
        ):
            publish(session, self._queue, job)
        if changed:
            session.commit()
        refreshed = repo.get_for_execution(job.id)
        return refreshed if refreshed is not None else job

    def sweep(self, database: Database) -> ReconcileReport:
        """Apply the rules to every job that needs it (worker start/idle, CLI)."""
        report = ReconcileReport()
        with database.session() as session:
            repo = JobRepository(session)
            for job_id in repo.running_started_before(
                self._running_cutoff(), limit=RECONCILE_BATCH
            ):
                report.timed_out += self._time_out(repo, job_id)
            for job_id in repo.queued_before(self._queue_cutoff(), limit=RECONCILE_BATCH):
                report.expired += self._expire(repo, job_id)
            session.commit()
            for job in repo.never_enqueued_before(self._enqueue_cutoff(), limit=RECONCILE_BATCH):
                report.published += publish(session, self._queue, job)
        if report != ReconcileReport():
            logger.info("jobs_reconciled", extra=vars(report))
        return report

    def worker_restarted(self, database: Database, worker: str) -> int:
        """A restarted worker's previous process is gone: its running jobs cannot finish."""
        with database.session() as session:
            repo = JobRepository(session)
            lost = 0
            for job_id in repo.running_on_worker(worker, limit=RECONCILE_BATCH):
                lost += repo.fail(
                    job_id,
                    sources={JobStatus.RUNNING},
                    code=WORKER_LOST_CODE,
                    message=WORKER_LOST_MESSAGE,
                )
                logger.warning("job_worker_lost", extra={"job_id": str(job_id)})
            session.commit()
        return lost

    @staticmethod
    def _time_out(repo: JobRepository, job_id: uuid.UUID) -> bool:
        failed = repo.fail(
            job_id, sources={JobStatus.RUNNING}, code=TIMED_OUT_CODE, message=TIMED_OUT_MESSAGE
        )
        if failed:
            logger.warning("job_timed_out", extra={"job_id": str(job_id)})
        return failed

    @staticmethod
    def _expire(repo: JobRepository, job_id: uuid.UUID) -> bool:
        failed = repo.fail(
            job_id,
            sources={JobStatus.QUEUED},
            code=QUEUE_TIMEOUT_CODE,
            message=QUEUE_TIMEOUT_MESSAGE,
        )
        if failed:
            logger.warning("job_queue_timeout", extra={"job_id": str(job_id)})
        return failed


def _before(moment: datetime | None, cutoff: datetime) -> bool:
    return moment is not None and moment < cutoff


# --- use cases -------------------------------------------------------------------------------


class JobService:
    def __init__(
        self,
        session: Session,
        storage: ObjectStorage,
        settings: Settings,
        queue: JobQueue | None,
        *,
        ml_available: bool,
        llm_usage: LLMUsageLimiter | None = None,
        clock: Clock = utc_now,
    ) -> None:
        """``ml_available``: ML jobs need the LLM planner (the ML route) and MLflow.
        ``llm_usage``: the per-user daily LLM limit (applies to real providers only)."""
        self._session = session
        self._storage = storage
        self._settings = settings
        self._queue = queue
        self._ml_available = ml_available
        self._llm_usage = llm_usage
        self._jobs = JobRepository(session)
        self._reconciler = JobReconciler(settings, queue, clock)

    def submit(
        self,
        *,
        owner_id: uuid.UUID,
        dataset_id: uuid.UUID,
        job_type: JobType,
        question: str,
        version_id: uuid.UUID | None = None,
        request_id: str | None = None,
    ) -> Job:
        if self._queue is None:
            raise JobQueueUnavailableError()
        if job_type is JobType.ML and not self._ml_available:
            raise MLJobsUnavailableError()
        pinned_version = self._resolve_version(owner_id, dataset_id, version_id)
        active_limit = self._settings.job_max_active_per_user
        if active_limit and self._jobs.count_unfinished(owner_id) >= active_limit:
            raise TooManyActiveJobsError(details={"max_active_jobs": active_limit})
        if self._llm_usage is not None and self._settings.llm_usage_limited:
            self._llm_usage.check(owner_id)  # fail fast: no job that could only fail
        document = JobRequestDocument(question=question)

        job_id = uuid.uuid4()
        request_key = keys.job_request_key(dataset_id, job_id)
        store_document(self._storage, request_key, document)
        job = Job(
            id=job_id,
            owner_id=owner_id,
            dataset_id=dataset_id,
            dataset_version_id=pinned_version,
            job_type=job_type.value,
            status=JobStatus.QUEUED.value,
            workflow_id=uuid.uuid4(),
            request_id=request_id,
            retry_count=0,
            cancellation_requested=False,
        )
        try:
            self._jobs.add(job)
            self._session.commit()
        except Exception:
            self._session.rollback()
            remove_object(self._storage, request_key)  # compensation: nothing references it
            raise
        logger.info(
            "job_submitted",
            extra={
                "job_id": str(job.id),
                "workflow_id": str(job.workflow_id),
                "job_type": job.job_type,
                "dataset_id": str(dataset_id),
            },
        )
        # The caller publishes it after responding (publish_job).
        return self._current(job.id, owner_id)

    def _resolve_version(
        self, owner_id: uuid.UUID, dataset_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> uuid.UUID:
        datasets = DatasetRepository(self._session)
        if datasets.get_owned(dataset_id, owner_id) is None:
            raise DatasetNotFoundError()
        if version_id is not None:
            if datasets.get_version_owned(dataset_id, version_id, owner_id) is None:
                raise DatasetVersionNotFoundError()
            return version_id
        latest = datasets.latest_versions_owned(owner_id, [dataset_id]).get(dataset_id)
        if latest is None:
            raise DatasetVersionNotFoundError()
        return latest.id

    def _current(self, job_id: uuid.UUID, owner_id: uuid.UUID) -> Job:
        job = self._jobs.get_owned(job_id, owner_id)
        if job is None:
            raise JobNotFoundError()
        return job

    def get(self, owner_id: uuid.UUID, job_id: uuid.UUID) -> Job:
        job = self._current(job_id, owner_id)
        if is_terminal(job.status):
            return job
        return self._reconciler.reconcile_job(self._session, job)

    def list(
        self,
        owner_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        status: JobStatus | None = None,
        dataset_id: uuid.UUID | None = None,
    ) -> tuple[Sequence[Job], int]:
        items = self._jobs.list_owned(
            owner_id, limit=limit, offset=offset, status=status, dataset_id=dataset_id
        )
        items = [
            job if is_terminal(job.status) else self._reconciler.reconcile_job(self._session, job)
            for job in items
        ]
        return items, self._jobs.count_owned(owner_id, status=status, dataset_id=dataset_id)

    def cancel(self, owner_id: uuid.UUID, job_id: uuid.UUID) -> Job:
        """queued: cancelled at once (it never runs). running: cancellation requested; the
        worker stops at its next workflow step. Finished: 409 (cancelled: idempotent)."""
        job = self._current(job_id, owner_id)
        if job.status == JobStatus.QUEUED:
            cancelled = self._jobs.cancel(job_id, sources={JobStatus.QUEUED})
            if cancelled is not None:
                self._session.commit()
                logger.info("job_cancelled", extra={"job_id": str(job_id), "stage": "queued"})
                return self._current(job_id, owner_id)
        flagged = self._jobs.request_cancellation(job_id, owner_id)
        if flagged is not None:
            self._session.commit()
            logger.info("job_cancellation_requested", extra={"job_id": str(job_id)})
            return self._current(job_id, owner_id)
        self._session.rollback()
        job = self._current(job_id, owner_id)
        if job.status == JobStatus.CANCELLED:
            return job
        raise JobNotCancellableError()

    def result(self, owner_id: uuid.UUID, job_id: uuid.UUID) -> tuple[Job, Any | None]:
        """The finished job and its stored outcome document (None if it never ran)."""
        job = self.get(owner_id, job_id)
        if not is_terminal(job.status):
            raise JobNotFinishedError()
        if job.result_reference is None:
            return job, None
        try:
            return job, load_document(self._storage, job.result_reference)
        except ObjectNotFoundError:
            logger.error("job_result_missing", extra={"job_id": str(job_id)})
            raise JobResultUnavailableError() from None
        except ValueError:  # not JSON: never echoed, reported like a missing result
            logger.error("job_result_corrupt", extra={"job_id": str(job_id)})
            raise JobResultUnavailableError() from None
