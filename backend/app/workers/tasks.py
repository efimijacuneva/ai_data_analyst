"""The Celery tasks: a thin execution boundary around ``JobRunner``.

Exactly two tasks exist, one per ``JobType``, registered under fixed names. A task
receives one argument, the job id, validates it, hands it to the runner and turns the
runner's decision into a Celery retry. It holds no business logic: no analysis, no ML, no
workflow code, no state transitions of its own.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from celery import Celery, Task

from app.db.database import Database
from app.db.models.job import JobType
from app.services.jobs import JobReconciler
from app.workers.celery_app import TASK_NAMES
from app.workers.runner import JobInfrastructureError, JobRunner, retry_delay

logger = logging.getLogger(__name__)


@dataclass
class WorkerRuntime:
    """What a worker process shares between its tasks (built once per process)."""

    runner: JobRunner
    reconciler: JobReconciler
    database: Database
    max_retries: int

    def after_job(self) -> None:
        """Opportunistic recovery after each job; never fails the task."""
        try:
            self.reconciler.sweep(self.database)
        except Exception as exc:
            logger.warning("job_reconcile_failed", extra={"error_type": type(exc).__name__})


def parse_job_id(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def execute(
    task: Task[Any, Any], runtime: WorkerRuntime, job_type: JobType, raw_id: object
) -> None:
    job_id = parse_job_id(raw_id)
    if job_id is None:
        # Never retried and never logged verbatim: only our API publishes these messages.
        logger.error("job_payload_rejected", extra={"job_type": job_type.value})
        return
    request = task.request
    attempt = int(request.retries or 0)
    try:
        decision = runtime.runner.run(
            job_id, job_type, attempt=attempt, task_id=request.id, worker=request.hostname
        )
    except JobInfrastructureError:
        if attempt >= runtime.max_retries:
            # The job stays queued; reconciliation fails it at the queue timeout.
            logger.error("job_retries_exhausted", extra={"job_id": str(job_id)})
            return
        _retry(task, runtime, job_id, retry_delay(attempt))
        return
    if decision.retry_in is not None:
        _retry(task, runtime, job_id, decision.retry_in)
        return
    runtime.after_job()


def _retry(task: Task[Any, Any], runtime: WorkerRuntime, job_id: uuid.UUID, delay: float) -> None:
    try:
        retry = task.retry(countdown=delay, max_retries=runtime.max_retries, throw=False)
    except Exception as exc:  # the retry message could not be published
        logger.error(
            "job_retry_publish_failed",
            extra={"job_id": str(job_id), "error_type": type(exc).__name__},
        )
        runtime.runner.message_lost(job_id)
        return
    raise retry


def register_tasks(app: Celery, runtime: WorkerRuntime) -> dict[JobType, Task[Any, Any]]:
    """Register the job tasks on the worker's Celery app (and nothing else)."""
    options: dict[str, Any] = {
        "bind": True,
        "acks_late": True,
        "reject_on_worker_lost": True,
        "max_retries": runtime.max_retries,
        "ignore_result": True,
        "typing": True,
    }

    @app.task(name=TASK_NAMES[JobType.ANALYSIS], **options)
    def run_analysis_job(self: Task[Any, Any], job_id: str) -> None:
        execute(self, runtime, JobType.ANALYSIS, job_id)

    @app.task(name=TASK_NAMES[JobType.ML], **options)
    def run_ml_job(self: Task[Any, Any], job_id: str) -> None:
        execute(self, runtime, JobType.ML, job_id)

    return {JobType.ANALYSIS: run_analysis_job, JobType.ML: run_ml_job}
