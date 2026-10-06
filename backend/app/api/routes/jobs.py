"""Background jobs: submit a question, follow its progress, fetch the result, cancel.

Submitting never runs the workflow in the request: the job is stored, its task is queued
(Redis) and the response is 202 with the job. A Celery worker runs the LangGraph workflow
(analysis or ML route) and records the outcome. Everything is owner-scoped: another user's
dataset or job is indistinguishable from a missing one (404). See docs/jobs.md.
"""

import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Query, Response, status
from pydantic import ValidationError

from app.agents.outcome import WorkflowOutcome
from app.api.dependencies import (
    MAX_LIST_OFFSET,
    CurrentUser,
    DatabaseDep,
    JobQueueDep,
    JobServiceDep,
    JobSubmitRateLimit,
)
from app.core.logging import request_id_var
from app.db.models.job import JobStatus
from app.schemas.errors import ErrorResponse
from app.schemas.jobs import JobCreate, JobList, JobRead, JobResult
from app.services.jobs import JobResultUnavailableError, publish_job

logger = logging.getLogger(__name__)

router = APIRouter(tags=["jobs"])


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


@router.post(
    "/datasets/{dataset_id}/jobs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a question as a background job (analysis or ML)",
    description=(
        "Validates the dataset and version, stores the job and queues it; returns at once "
        "with `status: queued`. Poll `GET /jobs/{id}` until the status is `succeeded`, "
        "`failed` or `cancelled`, then read `GET /jobs/{id}/result`. With the default "
        "offline provider (LLM_PROVIDER=fake) only registered example questions are "
        "understood (e.g. analysis: 'total revenue by category', ml: 'predict churn')."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Dataset or version not found (or owned by another user)."),
        422: _error("Invalid body: unknown job_type, empty or too long question."),
        429: _error(
            "Submission rate limit (RATE_LIMITED), too many unfinished jobs "
            "(TOO_MANY_ACTIVE_JOBS) or the daily LLM limit (LLM_USAGE_LIMIT_EXCEEDED)."
        ),
        503: _error(
            "Background processing (JOB_QUEUE_UNAVAILABLE), ML (ML_UNAVAILABLE) or storage "
            "(STORAGE_UNAVAILABLE) is not available."
        ),
    },
    dependencies=[JobSubmitRateLimit],
)
def submit_job(
    dataset_id: uuid.UUID,
    body: JobCreate,
    user: CurrentUser,
    service: JobServiceDep,
    response: Response,
    background: BackgroundTasks,
    database: DatabaseDep,
    queue: JobQueueDep,
) -> JobRead:
    job = service.submit(
        owner_id=user.id,
        dataset_id=dataset_id,
        job_type=body.job_type,
        question=body.question,
        version_id=body.version_id,
        request_id=request_id_var.get(),
    )
    # Published once the response is sent: a slow or unreachable broker never delays the
    # client, and a job that could not be published is recovered by reconciliation.
    background.add_task(publish_job, database, queue, job.id)
    response.headers["Location"] = f"/api/v1/jobs/{job.id}"
    return JobRead.from_job(job)


@router.get("/jobs", summary="List your jobs", responses={401: _error("Not authenticated.")})
def list_jobs(
    user: CurrentUser,
    service: JobServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=MAX_LIST_OFFSET)] = 0,
    job_status: Annotated[JobStatus | None, Query(alias="status")] = None,
    dataset_id: uuid.UUID | None = None,
) -> JobList:
    items, total = service.list(
        user.id, limit=limit, offset=offset, status=job_status, dataset_id=dataset_id
    )
    return JobList(
        items=[JobRead.from_job(job) for job in items], total=total, limit=limit, offset=offset
    )


@router.get(
    "/jobs/{job_id}",
    summary="A job's status",
    responses={401: _error("Not authenticated."), 404: _error("Job not found.")},
)
def get_job(job_id: uuid.UUID, user: CurrentUser, service: JobServiceDep) -> JobRead:
    return JobRead.from_job(service.get(user.id, job_id))


@router.post(
    "/jobs/{job_id}/cancel",
    summary="Cancel a job",
    description=(
        "A queued job is cancelled at once (200) and never runs. A running job is flagged "
        "(202): the worker stops before its next workflow step, so work already in progress "
        "(an LLM call, a query, a training run) completes first. A cancelled job never "
        "reports success. Cancelling a cancelled job is a no-op."
    ),
    responses={
        202: {"model": JobRead, "description": "Cancellation requested; the job is running."},
        401: _error("Not authenticated."),
        404: _error("Job not found."),
        409: _error("The job already succeeded or failed (JOB_NOT_CANCELLABLE)."),
    },
)
def cancel_job(
    job_id: uuid.UUID, user: CurrentUser, service: JobServiceDep, response: Response
) -> JobRead:
    job = service.cancel(user.id, job_id)
    if job.status == JobStatus.RUNNING:
        response.status_code = status.HTTP_202_ACCEPTED
    return JobRead.from_job(job)


@router.get(
    "/jobs/{job_id}/result",
    summary="A finished job's result (or failure details)",
    responses={
        401: _error("Not authenticated."),
        404: _error("Job not found."),
        409: _error("The job is still queued or running (JOB_NOT_FINISHED)."),
        503: _error("The stored result could not be read (JOB_RESULT_UNAVAILABLE)."),
    },
)
def get_job_result(job_id: uuid.UUID, user: CurrentUser, service: JobServiceDep) -> JobResult:
    job, document = service.result(user.id, job_id)
    try:
        outcome = WorkflowOutcome.model_validate(document) if document is not None else None
    except ValidationError:  # a stored document that no longer matches the schema
        logger.error("job_result_corrupt", extra={"job_id": str(job_id)})
        raise JobResultUnavailableError() from None
    return JobResult(job=JobRead.from_job(job), outcome=outcome)
