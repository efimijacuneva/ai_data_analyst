"""Test doubles for background jobs: an in-memory object store, a recording queue and an
inline queue that runs each job through the real ``JobRunner`` right after publishing.

The inline queue is a test-only stand-in for Celery + a worker: it lets API tests submit a
job (202), have it executed exactly as the worker would (same runner, same retries), then
read the result over HTTP. Production always uses ``CeleryJobQueue``.
"""

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.db.database import Database
from app.db.models.job import JobType
from app.services.jobs import JobQueueUnavailableError
from app.services.storage.base import (
    ObjectNotFoundError,
    StorageUnavailableError,
    validate_object_key,
)
from app.workers.runner import JobRunner


@dataclass
class MemoryStorage:
    """ObjectStorage in a dict. ``fail`` makes the named operations raise as S3 would."""

    objects: dict[str, bytes] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)

    def _maybe_fail(self, operation: str) -> None:
        if operation in self.fail:
            raise StorageUnavailableError()

    def put_file(self, key: str, path: Path, *, content_type: str) -> None:
        validate_object_key(key)
        self._maybe_fail("put")
        self.objects[key] = path.read_bytes()

    def download_file(self, key: str, path: Path) -> None:
        validate_object_key(key)
        self._maybe_fail("download")
        if key not in self.objects:
            raise ObjectNotFoundError(key)
        path.write_bytes(self.objects[key])

    def exists(self, key: str) -> bool:
        return key in self.objects

    def delete(self, key: str) -> None:
        self._maybe_fail("delete")
        self.objects.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        doomed = [key for key in self.objects if key.startswith(prefix)]
        for key in doomed:
            del self.objects[key]
        return len(doomed)

    def check(self) -> None:
        self._maybe_fail("check")


@dataclass
class RecordingJobQueue:
    """Records what would be published; ``broken`` simulates an unreachable broker."""

    sent: list[tuple[JobType, uuid.UUID, str]] = field(default_factory=list)
    broken: bool = False

    def enqueue(self, job_type: JobType, job_id: uuid.UUID) -> str:
        if self.broken:
            raise JobQueueUnavailableError()
        task_id = str(uuid.uuid4())
        self.sent.append((job_type, job_id, task_id))
        return task_id


def run_like_the_worker(
    runner: JobRunner,
    job_type: JobType,
    job_id: uuid.UUID,
    *,
    task_id: str | None = None,
    max_retries: int = 2,
    worker: str = "celery@test-worker",
) -> int:
    """Run a job with the task's retry semantics (without the countdown sleeps).
    Returns the number of attempts."""
    attempt = 0
    while True:
        decision = runner.run(job_id, job_type, attempt=attempt, task_id=task_id, worker=worker)
        attempt += 1
        if decision.retry_in is None or attempt > max_retries:
            return attempt


@dataclass
class InlineJobQueue:
    """Publishes and immediately executes (after the API committed the job)."""

    runner: JobRunner | None = None
    sent: list[tuple[JobType, uuid.UUID]] = field(default_factory=list)
    max_retries: int = 2

    def enqueue(self, job_type: JobType, job_id: uuid.UUID) -> str:
        self.sent.append((job_type, job_id))
        task_id = str(uuid.uuid4())
        if self.runner is not None:
            run_like_the_worker(
                self.runner, job_type, job_id, task_id=task_id, max_retries=self.max_retries
            )
        return task_id


def age_job(database: Database, job_id: uuid.UUID | str, *, seconds: int, **columns: str) -> None:
    """Move a job's timestamps into the past (reconciliation tests). ``columns`` names the
    timestamp columns to shift (default: created_at and updated_at)."""
    names = list(columns) or ["created_at", "updated_at"]
    assignments = ", ".join(f"{name} = {name} - make_interval(secs => :s)" for name in names)
    with database.engine.begin() as connection:
        connection.execute(text("ALTER TABLE jobs DISABLE TRIGGER trg_jobs_guard"))
        connection.execute(
            text(f"UPDATE jobs SET {assignments} WHERE id = :id"),
            {"s": seconds, "id": str(job_id)},
        )
        connection.execute(text("ALTER TABLE jobs ENABLE TRIGGER trg_jobs_guard"))


def job_row(database: Database, job_id: uuid.UUID | str) -> dict[str, Any]:
    with database.engine.connect() as connection:
        row = (
            connection.execute(text("SELECT * FROM jobs WHERE id = :id"), {"id": str(job_id)})
            .mappings()
            .one()
        )
    return dict(row)


# --- HTTP helpers ---------------------------------------------------------------------------

JOBS = "/api/v1/jobs"


def submit_job(
    client: Any,
    headers: dict[str, str],
    dataset_id: str,
    question: str,
    *,
    job_type: str = "analysis",
    **extra: Any,
) -> Any:
    return client.post(
        f"/api/v1/datasets/{dataset_id}/jobs",
        headers=headers,
        json={"job_type": job_type, "question": question, **extra},
    )


def ask(
    client: Any,
    headers: dict[str, str],
    dataset_id: str,
    question: str,
    *,
    job_type: str = "analysis",
    **extra: Any,
) -> dict[str, Any]:
    """Submit a job (run inline by the test queue) and return its result document."""
    submitted = submit_job(client, headers, dataset_id, question, job_type=job_type, **extra)
    assert submitted.status_code == 202, submitted.text
    result = client.get(f"{JOBS}/{submitted.json()['id']}/result", headers=headers)
    assert result.status_code == 200, result.text
    body: dict[str, Any] = result.json()
    return body


def succeeded(body: dict[str, Any]) -> dict[str, Any]:
    """The workflow result of a successful job."""
    assert body["job"]["status"] == "succeeded", body["job"]
    assert body["outcome"]["failure"] is None
    result: dict[str, Any] = body["outcome"]["result"]
    assert result["workflow_id"] == body["job"]["workflow_id"]
    return result


def failed(body: dict[str, Any]) -> dict[str, Any]:
    """The failure details of a failed job (its code equals the job's error code)."""
    assert body["job"]["status"] == "failed", body["job"]
    failure: dict[str, Any] = body["outcome"]["failure"]
    assert failure["code"] == body["job"]["error_code"]
    assert failure["message"] == body["job"]["error_message"]
    return failure
