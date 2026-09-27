"""The jobs table and its state machine on real PostgreSQL: conditional transitions,
the guard trigger, concurrent claims, timestamps, retry counts, owner scoping."""

import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.database import Database
from app.db.models.dataset import Dataset, DatasetVersion
from app.db.models.job import TRANSITIONS, Job, JobStatus, JobType
from app.db.models.ml_model import MLModel
from app.db.models.user import User
from app.db.repositories.jobs import InvalidJobTransitionError, JobRepository
from tests.job_fakes import job_row

pytestmark = pytest.mark.integration


@pytest.fixture
def owner(database: Database) -> Iterator[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """(user, dataset, version) rows to hang jobs on."""
    user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x" * 20)
    with database.session() as session:
        session.add(user)
        session.flush()
        dataset = Dataset(owner_id=user.id, name="d")
        session.add(dataset)
        session.flush()
        version = DatasetVersion(
            dataset_id=dataset.id,
            version_number=1,
            original_filename="d.csv",
            file_format="csv",
            content_type="text/csv",
            size_bytes=10,
            sha256="0" * 64,
            original_object_key=f"datasets/{dataset.id}/v/o.csv",
            parquet_object_key=f"datasets/{dataset.id}/v/d.parquet",
            parquet_size_bytes=10,
            row_count=1,
            column_count=1,
            column_schema=[{"name": "a", "dtype": "int64", "logical_type": "integer"}],
            profiling_status="completed",
        )
        session.add(version)
        session.commit()
        yield user.id, dataset.id, version.id


def new_job(database: Database, owner: tuple[uuid.UUID, uuid.UUID, uuid.UUID], **kw: Any) -> Job:
    user_id, dataset_id, version_id = owner
    job = Job(
        owner_id=user_id,
        dataset_id=dataset_id,
        dataset_version_id=version_id,
        job_type=kw.pop("job_type", JobType.ANALYSIS.value),
        status=JobStatus.QUEUED.value,
        workflow_id=kw.pop("workflow_id", uuid.uuid4()),
        retry_count=0,
        cancellation_requested=False,
        **kw,
    )
    with database.session() as session:
        JobRepository(session).add(job)
        session.commit()
    return job


def _raw_update(database: Database, job_id: uuid.UUID, assignment: str) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            text(f"UPDATE jobs SET {assignment} WHERE id = :id"),
            {"id": str(job_id)},
        )


def test_a_new_job_is_queued_and_owned(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    row = job_row(database, job.id)

    assert (row["status"], row["retry_count"], row["cancellation_requested"]) == (
        "queued", 0, False,
    )  # fmt: skip
    assert row["owner_id"] == owner[0]
    assert row["created_at"] is not None
    assert (row["started_at"], row["completed_at"], row["enqueued_at"]) == (None, None, None)
    with database.session() as session:
        repo = JobRepository(session)
        assert repo.get_owned(job.id, owner[0]) is not None
        assert repo.get_owned(job.id, uuid.uuid4()) is None  # someone else: not found
        assert repo.count_owned(owner[0]) == 1
        assert repo.count_owned(owner[0], status=JobStatus.RUNNING) == 0
        assert len(repo.list_owned(owner[0], limit=5, offset=0, dataset_id=owner[1])) == 1


def test_the_happy_path_sets_every_timestamp(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    with database.session() as session:
        repo = JobRepository(session)
        assert repo.mark_enqueued(job.id, "task-1")
        claimed = repo.claim(job.id, task_id="task-1", worker="celery@w1", attempt=1)
        session.commit()
        assert claimed is not None
        assert claimed.status == "running"
        assert (
            repo.succeed(job.id, result_reference="k", model_id=None, mlflow_run_id=None)
            is JobStatus.SUCCEEDED
        )
        session.commit()
    row = job_row(database, job.id)

    assert row["status"] == "succeeded"
    assert row["enqueued_at"] <= row["started_at"] <= row["completed_at"]
    assert (row["celery_task_id"], row["worker_hostname"], row["retry_count"]) == (
        "task-1", "celery@w1", 1,
    )  # fmt: skip
    assert row["result_reference"] == "k"
    assert row["updated_at"] >= row["created_at"]


def test_only_one_of_many_concurrent_workers_claims_a_job(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    barrier = threading.Barrier(8)
    winners: list[str] = []

    def worker(name: str) -> None:
        with database.session() as session:
            barrier.wait()
            if JobRepository(session).claim(job.id, task_id=name, worker=name, attempt=0):
                winners.append(name)
            session.commit()

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(winners) == 1
    assert job_row(database, job.id)["worker_hostname"] == winners[0]


def test_a_cancel_request_racing_a_success_never_reports_success(
    database: Database, owner: Any
) -> None:
    job = new_job(database, owner)
    with database.session() as session:
        repo = JobRepository(session)
        repo.claim(job.id, task_id=None, worker=None, attempt=0)
        repo.request_cancellation(job.id, owner[0])
        final = repo.succeed(job.id, result_reference="k", model_id=None, mlflow_run_id="r")
        session.commit()

    row = job_row(database, job.id)
    assert final is JobStatus.CANCELLED
    assert (row["status"], row["result_reference"], row["error_code"]) == (
        "cancelled", None, "JOB_CANCELLED",
    )  # fmt: skip
    assert row["mlflow_run_id"] == "r"  # what training produced stays traceable


def test_release_for_retry_and_claim_again(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    with database.session() as session:
        repo = JobRepository(session)
        repo.claim(job.id, task_id="t", worker="w", attempt=0)
        assert repo.release_for_retry(job.id, retry_count=1)
        session.commit()
        row = job_row(database, job.id)
        assert (row["status"], row["started_at"], row["retry_count"]) == ("queued", None, 1)
        assert repo.claim(job.id, task_id="t", worker="w", attempt=1) is not None
        session.commit()
    assert job_row(database, job.id)["retry_count"] == 1


def test_a_flagged_job_is_not_released_for_retry(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    with database.session() as session:
        repo = JobRepository(session)
        repo.claim(job.id, task_id=None, worker=None, attempt=0)
        repo.request_cancellation(job.id, owner[0])
        assert not repo.release_for_retry(job.id, retry_count=1)
        assert repo.cancellation_requested(job.id)


@pytest.mark.parametrize(
    ("setup", "sources", "target"),
    [
        ([], {JobStatus.SUCCEEDED}, JobStatus.RUNNING),
        ([], {JobStatus.FAILED}, JobStatus.RUNNING),
        ([], {JobStatus.CANCELLED}, JobStatus.SUCCEEDED),
        ([], {JobStatus.QUEUED}, JobStatus.SUCCEEDED),
    ],
)
def test_invalid_transitions_are_refused_before_sql(
    database: Database, setup: list[str], sources: set[JobStatus], target: JobStatus
) -> None:
    with database.session() as session, pytest.raises(InvalidJobTransitionError):
        JobRepository(session)._transition(uuid.uuid4(), sources, target, {})


def test_the_transition_table_is_the_documented_state_machine() -> None:
    assert {
        JobStatus.QUEUED: {JobStatus.RUNNING, JobStatus.CANCELLED, JobStatus.FAILED},
        JobStatus.RUNNING: {
            JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.QUEUED,
        },
        JobStatus.SUCCEEDED: set(),
        JobStatus.FAILED: set(),
        JobStatus.CANCELLED: set(),
    } == TRANSITIONS  # fmt: skip


def test_conditional_updates_do_nothing_in_the_wrong_state(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    with database.session() as session:
        repo = JobRepository(session)
        assert repo.succeed(job.id, result_reference="k", model_id=None, mlflow_run_id=None) is None
        assert not repo.release_for_retry(job.id, retry_count=1)
        assert repo.request_cancellation(job.id, owner[0]) is None  # not running
        assert repo.cancel(job.id, sources={JobStatus.QUEUED}) is not None
        session.commit()
        assert repo.claim(job.id, task_id=None, worker=None, attempt=0) is None  # cancelled
        assert not repo.mark_enqueued(job.id, "t")
        assert not repo.mark_not_enqueued(job.id)
    assert job_row(database, job.id)["status"] == "cancelled"


@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'succeeded'",  # queued -> succeeded: not a transition
        "owner_id = gen_random_uuid()",
        "workflow_id = gen_random_uuid()",
        "job_type = 'ml'",
        "dataset_version_id = gen_random_uuid()",
        "created_at = now() - interval '1 day'",
    ],
)
def test_the_trigger_refuses_invalid_changes(
    database: Database, owner: Any, assignment: str
) -> None:
    job = new_job(database, owner)

    with pytest.raises((IntegrityError, DBAPIError)):
        _raw_update(database, job.id, assignment)


def test_finished_jobs_are_immutable_in_the_database(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    _raw_update(database, job.id, "status = 'cancelled', completed_at = now()")

    with pytest.raises((IntegrityError, DBAPIError)):
        _raw_update(database, job.id, "cancellation_requested = false")


@pytest.mark.parametrize(
    "assignment",
    [
        "status = 'running'",  # running without started_at
        "status = 'failed', completed_at = now()",  # failed without an error code
        "status = 'cancelled'",  # terminal without completed_at
        "retry_count = -1",
    ],
)
def test_check_constraints_keep_rows_consistent(
    database: Database, owner: Any, assignment: str
) -> None:
    job = new_job(database, owner)

    with pytest.raises(IntegrityError):
        _raw_update(database, job.id, assignment)


def test_workflow_ids_are_unique(database: Database, owner: Any) -> None:
    job = new_job(database, owner)

    with pytest.raises(IntegrityError):
        new_job(database, owner, workflow_id=job.workflow_id)


def test_deleting_the_dataset_deletes_its_jobs(database: Database, owner: Any) -> None:
    job = new_job(database, owner)
    with database.engine.begin() as connection:
        connection.execute(text("DELETE FROM datasets WHERE id = :id"), {"id": str(owner[1])})

    with database.session() as session:
        assert JobRepository(session).get_for_execution(job.id) is None


def test_at_most_one_model_per_workflow(database: Database, owner: Any) -> None:
    user_id, dataset_id, version_id = owner
    workflow_id = uuid.uuid4()

    def model(run: str) -> MLModel:
        return MLModel(
            owner_id=user_id,
            dataset_id=dataset_id,
            dataset_version_id=version_id,
            workflow_id=workflow_id,
            plan_version="1",
            task_type="classification",
            target_column="t",
            model_family="logistic_regression",
            selection_metric="f1",
            plan={},
            feature_schema=[],
            test_metrics={},
            evaluation={},
            mlflow_experiment_id="1",
            mlflow_run_id=run,
            artifact_sha256="a" * 64,
            artifact_size_bytes=1,
            app_version="0",
        )

    with database.session() as session:
        session.add(model("run-1"))
        session.commit()
        session.add(model("run-2"))
        with pytest.raises(IntegrityError):
            session.commit()
