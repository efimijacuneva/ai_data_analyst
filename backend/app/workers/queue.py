"""Publishing job tasks to Redis (the API side of the queue).

A message carries exactly one positional argument, the job id as a string. Everything
else (owner, dataset, question, limits) the worker reads from PostgreSQL and object
storage, so nothing sensitive or large ever passes through the broker.
"""

import logging
import uuid

from celery import Celery

from app.db.models.job import JobType
from app.services.jobs import JobQueueUnavailableError
from app.workers.celery_app import QUEUES, TASK_NAMES

logger = logging.getLogger(__name__)


def task_arguments(job_id: uuid.UUID) -> list[str]:
    """The complete task payload."""
    return [str(job_id)]


class CeleryJobQueue:
    def __init__(self, celery: Celery) -> None:
        self._celery = celery

    def enqueue(self, job_type: JobType, job_id: uuid.UUID) -> str:
        task_id = str(uuid.uuid4())
        try:
            self._celery.send_task(
                TASK_NAMES[job_type],
                args=task_arguments(job_id),
                task_id=task_id,
                queue=QUEUES[job_type],
            )
        except Exception as exc:  # broker unreachable, timeout, connection reset
            # The exception type only: broker errors can include the (credentialed) URL.
            logger.warning(
                "job_queue_publish_failed",
                extra={"job_id": str(job_id), "error_type": type(exc).__name__},
            )
            raise JobQueueUnavailableError() from None
        return task_id
