"""Executes one background job: claim it, run the existing workflow, record the outcome.

This is the application side of a Celery task (the task itself only passes the job id
and schedules retries). There is no analysis or ML logic here: the job's question goes
to the same ``AnalysisWorkflow`` the rest of the system uses, with tools bound to the
owner recorded on the job row.

Guarantees:

* **One executor per job.** ``claim`` is a conditional UPDATE queued -> running; a
  duplicate or redelivered message finds the job running or finished and exits.
* **Stable identity.** Every attempt reuses the job's ``workflow_id``: one logical
  Langfuse trace, and MLflow runs tagged with the same workflow id.
* **Bounded retries, transient failures only.** Provider unavailable/rate limited/timed
  out, or storage briefly unreachable, is retried (at most CELERY_TASK_MAX_RETRIES times,
  with backoff). Anything else fails the job at once. An attempt that reached ML training
  is never repeated, so a retry can never train a second model.
* **Honest end states.** Cancellation and the soft time limit are observed between
  workflow nodes; a success recorded after a cancellation request becomes ``cancelled``;
  a late result for a job that reconciliation already failed is discarded.
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError

from app.agents.nodes import StopCheck, WorkflowInterruption
from app.agents.outcome import workflow_outcome
from app.agents.state import Route, WorkflowState
from app.agents.workflow import AnalysisWorkflow, create_workflow_context
from app.core.admission import waiting_as_job
from app.core.config import Settings
from app.core.logging import bind_context
from app.db.database import Database
from app.db.models.job import Job, JobStatus, JobType
from app.db.repositories.jobs import CANCELLED_CODE, CANCELLED_MESSAGE, JobRepository
from app.llm.base import LLMProvider
from app.llm.usage import limit_usage
from app.observability.base import NOOP_TRACER, Tracer
from app.services.jobs import (
    TIMED_OUT_CODE,
    TIMED_OUT_MESSAGE,
    JobRequestDocument,
    load_document,
    remove_object,
    store_document,
)
from app.services.llm_usage import LLMUsageLimiter
from app.services.ml.tracking import ExperimentTracker
from app.services.storage import keys
from app.services.storage.base import ObjectNotFoundError, ObjectStorage, StorageUnavailableError

logger = logging.getLogger(__name__)

T = TypeVar("T")

# The job type narrows the workflow's routes: an analysis job can never train a model.
ROUTES_BY_TYPE: dict[JobType, frozenset[Route]] = {
    JobType.ANALYSIS: frozenset({"analysis"}),
    JobType.ML: frozenset({"ml"}),
}
# Workflow error codes worth another attempt: the provider SDK already retried the call,
# so these mean "the provider is having a bad minute", not "this request cannot work".
RETRYABLE_CODES = frozenset(
    {"LLM_UNAVAILABLE", "LLM_RATE_LIMITED", "LLM_TIMEOUT", "LLM_USAGE_UNAVAILABLE"}
)
# Nodes with lasting side effects (an MLflow run, a model row): never repeated by a retry.
SIDE_EFFECT_NODES = frozenset({"ml_trainer"})
RETRY_BASE_SECONDS = 10
RETRY_MAX_SECONDS = 300

INPUT_UNAVAILABLE_CODE = "JOB_INPUT_UNAVAILABLE"
INPUT_UNAVAILABLE_MESSAGE = "The job's input could not be read."
EXECUTION_FAILED_CODE = "JOB_EXECUTION_FAILED"
EXECUTION_FAILED_MESSAGE = "An unexpected error occurred while running the job."
RESULT_UNAVAILABLE_CODE = "JOB_RESULT_UNAVAILABLE"
RESULT_UNAVAILABLE_MESSAGE = "The job finished but its result could not be stored."
STORAGE_CODE = "STORAGE_UNAVAILABLE"
STORAGE_MESSAGE = "File storage is temporarily unavailable."

CANCELLED = WorkflowInterruption(code=CANCELLED_CODE, message=CANCELLED_MESSAGE)
TIMED_OUT = WorkflowInterruption(code=TIMED_OUT_CODE, message=TIMED_OUT_MESSAGE)


def retry_delay(attempt: int) -> float:
    """Exponential backoff: 10 s, 20 s, 40 s, ... capped at 5 minutes."""
    return float(min(RETRY_BASE_SECONDS * 2**attempt, RETRY_MAX_SECONDS))


@dataclass(frozen=True)
class RunDecision:
    """What the task should do next: nothing, or publish a retry after ``retry_in`` s."""

    retry_in: float | None = None


DONE = RunDecision()


class JobInfrastructureError(Exception):
    """The database was unreachable before the job was claimed: retry the message."""


@dataclass(frozen=True)
class _MLRefs:
    model_id: uuid.UUID | None = None
    mlflow_run_id: str | None = None


def _ml_refs(state: WorkflowState) -> _MLRefs:
    if state.ml_result is None:
        return _MLRefs()
    return _MLRefs(state.ml_result.model_id, state.ml_result.tracking.run_id)


class JobRunner:
    def __init__(
        self,
        *,
        database: Database,
        storage: ObjectStorage,
        settings: Settings,
        provider: LLMProvider | None = None,
        ml_tracker: ExperimentTracker | None = None,
        tracer: Tracer = NOOP_TRACER,
        monotonic: Callable[[], float] = time.monotonic,
        llm_usage: LLMUsageLimiter | None = None,
    ) -> None:
        self._database = database
        self._storage = storage
        self._settings = settings
        self._provider = provider
        self._llm_usage = llm_usage
        self._ml_tracker = ml_tracker
        self._tracer = tracer
        self._monotonic = monotonic

    # --- entry point ----------------------------------------------------------------------

    def run(
        self,
        job_id: uuid.UUID,
        job_type: JobType,
        *,
        attempt: int,
        task_id: str | None = None,
        worker: str | None = None,
    ) -> RunDecision:
        with bind_context(job_id=str(job_id)):
            job = self._claim(job_id, job_type, attempt=attempt, task_id=task_id, worker=worker)
            if job is None:
                return DONE
            # The persisted count is authoritative: claim() stored max(persisted, message
            # attempt), so a republished message (whose own counter restarts at 0) can never
            # reset the job's retry budget.
            with bind_context(user_id=str(job.owner_id), dataset_id=str(job.dataset_id)):
                return self._run_claimed(job, JobType(job.job_type), job.retry_count)

    def message_lost(self, job_id: uuid.UUID) -> None:
        """A retry message could not be published: reconciliation must publish again."""
        placeholder = Job(id=job_id)
        self._write(placeholder, lambda repo: repo.mark_not_enqueued(job_id))

    def _claim(
        self,
        job_id: uuid.UUID,
        job_type: JobType,
        *,
        attempt: int,
        task_id: str | None,
        worker: str | None,
    ) -> Job | None:
        try:
            with self._database.session() as session:
                repo = JobRepository(session)
                job = repo.get_for_execution(job_id)
                if job is None:  # e.g. its dataset (and so the job) was deleted
                    return self._skip(job_id, "not_found")
                if job.job_type != job_type:
                    return self._skip(job_id, "job_type_mismatch")
                if job.status != JobStatus.QUEUED:  # duplicate or late delivery
                    return self._skip(job_id, f"already_{job.status}")
                claimed = repo.claim(job_id, task_id=task_id, worker=worker, attempt=attempt)
                session.commit()
                if claimed is None:  # another worker won the race, or cancelled meanwhile
                    return self._skip(job_id, "not_claimable")
                return claimed
        except (OperationalError, InterfaceError) as exc:
            logger.warning(
                "job_claim_failed", extra={"job_id": str(job_id), "error_type": type(exc).__name__}
            )
            raise JobInfrastructureError() from None

    @staticmethod
    def _skip(job_id: uuid.UUID, reason: str) -> None:
        logger.info("job_skipped", extra={"job_id": str(job_id), "reason": reason})

    def _run_claimed(self, job: Job, job_type: JobType, attempt: int) -> RunDecision:
        started = self._monotonic()
        logger.info(
            "job_started",
            extra={
                "job_id": str(job.id),
                "workflow_id": str(job.workflow_id),
                "job_type": job.job_type,
                "celery_task_id": job.celery_task_id,
                "retry_count": attempt,
            },
        )
        try:
            question = self._question(job)
        except (ObjectNotFoundError, ValidationError):
            return self._fail(job, INPUT_UNAVAILABLE_CODE, INPUT_UNAVAILABLE_MESSAGE, started)
        except StorageUnavailableError:
            return self._retry_or_fail(
                job, attempt, STORAGE_CODE, STORAGE_MESSAGE, started, retryable=True
            )
        deadline = started + self._settings.celery_task_soft_time_limit
        try:
            state = self._execute(job, job_type, question, deadline)
        except Exception as exc:  # the workflow maps node errors itself; this is a crash
            logger.error(
                "job_execution_failed",
                extra={"job_id": str(job.id), "error_type": type(exc).__name__},
            )
            return self._fail(job, EXECUTION_FAILED_CODE, EXECUTION_FAILED_MESSAGE, started)
        return self._record(job, state, attempt, started)

    def _question(self, job: Job) -> str:
        document = load_document(self._storage, keys.job_request_key(job.dataset_id, job.id))
        return JobRequestDocument.model_validate(document).question

    def _execute(
        self, job: Job, job_type: JobType, question: str, deadline: float
    ) -> WorkflowState:
        stop_check = self._stop_check(job.id, deadline)
        with (
            self._database.session() as session,
            # A job waits longer than a request for a training or query slot, and stops
            # waiting when it is cancelled or reaches its deadline.
            waiting_as_job(self._settings.admission_job_wait_seconds, stop_check),
        ):
            context = create_workflow_context(
                session=session,
                storage=self._storage,
                settings=self._settings,
                owner_id=job.owner_id,  # tools act for the job's owner, nobody else
                # Every real-provider call is charged to the owner before it is made.
                provider=(
                    limit_usage(self._provider, self._llm_usage, job.owner_id)
                    if self._provider is not None
                    else None
                ),
                ml_tracker=self._ml_tracker,
                tracer=self._tracer,
                allowed_routes=ROUTES_BY_TYPE[job_type],
                stop_check=stop_check,
            )
            return AnalysisWorkflow(context).run(
                owner_id=job.owner_id,
                dataset_id=job.dataset_id,
                question=question,
                version_id=job.dataset_version_id,
                request_id=job.request_id,
                workflow_id=job.workflow_id,
                job_id=job.id,
            )

    def _stop_check(self, job_id: uuid.UUID, deadline: float) -> StopCheck:
        def check() -> WorkflowInterruption | None:
            if self._monotonic() >= deadline:
                return TIMED_OUT
            with self._database.session() as session:
                if JobRepository(session).cancellation_requested(job_id):
                    return CANCELLED
            return None

        return check

    # --- recording the outcome ------------------------------------------------------------

    def _record(self, job: Job, state: WorkflowState, attempt: int, started: float) -> RunDecision:
        refs = _ml_refs(state)
        error = state.fatal_error
        if state.status == "succeeded" or error is None:
            return self._succeed(job, state, refs, started)
        if error.code == CANCELLED_CODE:
            self._cancel(job, refs, started)
            return DONE
        retryable = error.code in RETRYABLE_CODES and not (
            SIDE_EFFECT_NODES & set(state.visited_nodes)
        )
        return self._retry_or_fail(
            job, attempt, error.code, error.message, started, retryable=retryable,
            state=state, refs=refs,
        )  # fmt: skip

    def _succeed(
        self, job: Job, state: WorkflowState, refs: _MLRefs, started: float
    ) -> RunDecision:
        key = keys.job_result_key(job.dataset_id, job.id)
        try:
            store_document(self._storage, key, workflow_outcome(state))
        except StorageUnavailableError:
            return self._fail(
                job, RESULT_UNAVAILABLE_CODE, RESULT_UNAVAILABLE_MESSAGE, started, refs=refs
            )
        final = self._write(
            job,
            lambda repo: repo.succeed(
                job.id,
                result_reference=key,
                model_id=refs.model_id,
                mlflow_run_id=refs.mlflow_run_id,
            ),
        )
        if final is not JobStatus.SUCCEEDED:
            # Cancelled meanwhile, or no longer this worker's (timed out by reconciliation,
            # or deleted with its dataset): the result must not be published.
            remove_object(self._storage, key)
        self._finished(job, final.value if final else None, None, started)
        return DONE

    def _cancel(self, job: Job, refs: _MLRefs, started: float) -> None:
        cancelled = self._write(
            job,
            lambda repo: repo.cancel(
                job.id,
                sources={JobStatus.RUNNING},
                model_id=refs.model_id,
                mlflow_run_id=refs.mlflow_run_id,
            ),
        )
        self._finished(job, JobStatus.CANCELLED if cancelled else None, CANCELLED_CODE, started)

    def _retry_or_fail(
        self,
        job: Job,
        attempt: int,
        code: str,
        message: str,
        started: float,
        *,
        retryable: bool,
        state: WorkflowState | None = None,
        refs: _MLRefs | None = None,
    ) -> RunDecision:
        if retryable and attempt < self._settings.celery_task_max_retries:
            released = self._write(
                job, lambda repo: repo.release_for_retry(job.id, retry_count=attempt + 1)
            )
            if released:
                delay = retry_delay(attempt)
                logger.warning(
                    "job_retry_scheduled",
                    extra={
                        "job_id": str(job.id),
                        "workflow_id": str(job.workflow_id),
                        "error_code": code,
                        "retry_count": attempt + 1,
                        "countdown_seconds": delay,
                    },
                )
                return RunDecision(retry_in=delay)
            if self._cancellation_requested(job.id):
                self._cancel(job, refs or _MLRefs(), started)
                return DONE
        return self._fail(job, code, message, started, state=state, refs=refs)

    def _fail(
        self,
        job: Job,
        code: str,
        message: str,
        started: float,
        *,
        state: WorkflowState | None = None,
        refs: _MLRefs | None = None,
    ) -> RunDecision:
        refs = refs or _MLRefs()
        key: str | None = None
        if state is not None:  # keep the failure details (issues, plan, steps) for the API
            key = keys.job_result_key(job.dataset_id, job.id)
            try:
                store_document(self._storage, key, workflow_outcome(state))
            except StorageUnavailableError:
                key = None
        failed = self._write(
            job,
            lambda repo: repo.fail(
                job.id,
                sources={JobStatus.RUNNING},
                code=code,
                message=message,
                result_reference=key,
                model_id=refs.model_id,
                mlflow_run_id=refs.mlflow_run_id,
            ),
        )
        if not failed and key is not None:
            remove_object(self._storage, key)
        self._finished(job, JobStatus.FAILED if failed else None, code, started)
        return DONE

    def _cancellation_requested(self, job_id: uuid.UUID) -> bool:
        try:
            with self._database.session() as session:
                return JobRepository(session).cancellation_requested(job_id)
        except (OperationalError, InterfaceError):
            return False

    def _write(self, job: Job, change: Callable[[JobRepository], T]) -> T | None:
        """One state change in its own transaction. If the database is unreachable the
        job stays running and reconciliation fails it at the hard limit."""
        try:
            with self._database.session() as session:
                result = change(JobRepository(session))
                session.commit()
                return result
        except (OperationalError, InterfaceError) as exc:
            logger.error(
                "job_state_write_failed",
                extra={"job_id": str(job.id), "error_type": type(exc).__name__},
            )
            return None

    def _finished(self, job: Job, status: str | None, code: str | None, started: float) -> None:
        if status is None:
            logger.warning(
                "job_result_discarded", extra={"job_id": str(job.id), "error_code": code}
            )
            return
        logger.info(
            "job_finished",
            extra={
                "job_id": str(job.id),
                "workflow_id": str(job.workflow_id),
                "job_type": job.job_type,
                "status": status,
                "error_code": code,
                "duration_ms": round((self._monotonic() - started) * 1000, 2),
            },
        )
