"""Job API contracts. Internal references (Celery task id, worker, object keys) are never
exposed; ``workflow_id`` is, because it is how a job is found in Langfuse and MLflow."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.agents.outcome import WorkflowOutcome
from app.db.models.job import Job, JobStatus, JobType
from app.services.jobs import MAX_QUESTION_LENGTH


class JobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_type: JobType = Field(
        description="`analysis`: answer with the analytical engine. `ml`: train and "
        "evaluate a model. The question must match (checked by intent routing)."
    )
    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)
    version_id: uuid.UUID | None = Field(
        default=None, description="Dataset version to use; defaults to the latest."
    )


class JobRead(BaseModel):
    id: uuid.UUID
    job_type: JobType
    status: JobStatus
    dataset_id: uuid.UUID
    dataset_version_id: uuid.UUID
    workflow_id: uuid.UUID
    retry_count: int
    cancellation_requested: bool
    error_code: str | None
    error_message: str | None
    result_available: bool
    model_id: uuid.UUID | None
    mlflow_run_id: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None

    @classmethod
    def from_job(cls, job: Job) -> "JobRead":
        return cls(
            id=job.id,
            job_type=JobType(job.job_type),
            status=JobStatus(job.status),
            dataset_id=job.dataset_id,
            dataset_version_id=job.dataset_version_id,
            workflow_id=job.workflow_id,
            retry_count=job.retry_count,
            cancellation_requested=job.cancellation_requested,
            error_code=job.error_code,
            error_message=job.error_message_safe,
            result_available=job.result_reference is not None,
            model_id=job.model_id,
            mlflow_run_id=job.mlflow_run_id,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
        )


class JobList(BaseModel):
    items: list[JobRead]
    total: int
    limit: int
    offset: int


class JobResult(BaseModel):
    """A finished job: the workflow's result on success, its failure details otherwise.
    ``outcome`` is null when the workflow never ran (cancelled while queued, timed out,
    lost worker)."""

    job: JobRead
    outcome: WorkflowOutcome | None
