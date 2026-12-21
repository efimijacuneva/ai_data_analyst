"""Worker process wiring: one Celery app, one runner and its dependencies per process.

Mirrors ``app.main.create_app`` for the API: the same database, storage, LLM provider,
MLflow tracker and tracer factories, built once per process and injected, so tests can
substitute any of them. The Celery CLI entrypoint is ``app.workers.main``.
"""

import logging
from dataclasses import dataclass

from celery import Celery

from app.agents.demo import demo_responder
from app.core.config import Settings
from app.core.counters import build_counter_store, for_usage_limits
from app.db.database import Database
from app.llm.base import LLMProvider
from app.llm.factory import build_llm_provider
from app.observability.base import Tracer
from app.observability.factory import build_tracer
from app.services.jobs import JobReconciler
from app.services.llm_usage import LLMUsageLimiter
from app.services.ml.tracking import ExperimentTracker, build_tracker
from app.services.storage.base import ObjectStorage
from app.services.storage.s3 import S3ObjectStorage
from app.workers.celery_app import build_celery_app
from app.workers.queue import CeleryJobQueue
from app.workers.runner import JobRunner
from app.workers.tasks import WorkerRuntime, register_tasks

logger = logging.getLogger(__name__)


@dataclass
class Worker:
    celery: Celery
    runtime: WorkerRuntime
    tracer: Tracer
    settings: Settings

    def ready(self, hostname: str | None) -> None:
        """On start: jobs this worker's previous process was running can never finish."""
        try:
            lost = (
                self.runtime.reconciler.worker_restarted(self.runtime.database, hostname)
                if hostname
                else 0
            )
            report = self.runtime.reconciler.sweep(self.runtime.database)
        except Exception as exc:  # the database may still be starting: recovery waits
            logger.warning("job_reconcile_failed", extra={"error_type": type(exc).__name__})
            return
        logger.info(
            "worker_ready",
            extra={
                "concurrency": self.settings.celery_worker_concurrency,
                "jobs_worker_lost": lost,
                "jobs_published": report.published,
            },
        )

    def shutdown(self) -> None:
        try:
            self.tracer.shutdown()  # flushes queued spans (bounded by its timeout)
        except Exception as exc:  # observability must never break shutdown
            logger.warning(
                "observability_error",
                extra={"operation": "shutdown", "error_type": type(exc).__name__},
            )
        self.runtime.database.dispose()
        logger.info("worker_shutdown")


def create_worker(
    settings: Settings,
    *,
    database: Database | None = None,
    storage: ObjectStorage | None = None,
    llm_provider: LLMProvider | None = None,
    ml_tracker: ExperimentTracker | None = None,
    tracer: Tracer | None = None,
    broker_url: str | None = None,
) -> Worker:
    db = database or Database.from_settings(settings)
    object_storage = storage or S3ObjectStorage.from_settings(settings)
    if llm_provider is None and settings.agent_planner == "llm":
        llm_provider = build_llm_provider(settings, fake_responder=demo_responder)
    if ml_tracker is None:
        ml_tracker = build_tracker(settings)
    workflow_tracer = tracer or build_tracer(settings)

    celery = build_celery_app(settings, broker_url=broker_url)
    runner = JobRunner(
        database=db,
        storage=object_storage,
        settings=settings,
        provider=llm_provider,
        ml_tracker=ml_tracker,
        tracer=workflow_tracer,
        llm_usage=LLMUsageLimiter(
            for_usage_limits(build_counter_store(settings)), settings.llm_daily_call_limit_per_user
        ),
    )
    runtime = WorkerRuntime(
        runner=runner,
        reconciler=JobReconciler(settings, CeleryJobQueue(celery)),
        database=db,
        max_retries=settings.celery_task_max_retries,
    )
    register_tasks(celery, runtime)
    return Worker(celery=celery, runtime=runtime, tracer=workflow_tracer, settings=settings)
