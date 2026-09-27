"""Run job reconciliation once (operations, cron, debugging):

    python -m app.workers.reconcile

Fails jobs that ran past the hard time limit or waited past the queue timeout, and
publishes queued jobs whose task message was never sent. Workers already do this when
they start and after every job; this command is for when no worker is running.
"""

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.database import Database
from app.services.jobs import JobQueue, JobReconciler, ReconcileReport
from app.workers.celery_app import build_celery_app
from app.workers.queue import CeleryJobQueue


def reconcile(
    settings: Settings, *, database: Database | None = None, queue: JobQueue | None = None
) -> ReconcileReport:
    db = database or Database.from_settings(settings)
    if queue is None and settings.celery_broker_url is not None:
        queue = CeleryJobQueue(build_celery_app(settings))
    try:
        return JobReconciler(settings, queue).sweep(db)
    finally:
        if database is None:
            db.dispose()


def main() -> None:  # pragma: no cover - thin CLI shell around reconcile()
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    reconcile(settings)


if __name__ == "__main__":  # pragma: no cover
    main()
