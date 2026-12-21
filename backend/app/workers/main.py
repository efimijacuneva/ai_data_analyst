"""Celery CLI entrypoint (imported only by the worker process):

    celery -A app.workers.main worker --queues analysis,ml

Settings come from the environment, exactly as for the API.
"""

from typing import Any

from celery.signals import setup_logging, worker_ready, worker_shutdown

from app.core.config import get_settings
from app.core.isolation import start_fork_server
from app.core.logging import configure_logging
from app.workers.worker import create_worker

settings = get_settings()
configure_logging(settings.log_level, settings.log_format)
worker = create_worker(settings)
celery_app = worker.celery
if "process" in (settings.ml_isolation, settings.data_isolation):
    # Jobs run in this process's threads (threads pool); start the fork server before the
    # first job, which must not wait for it while it holds an admission slot.
    start_fork_server()


@setup_logging.connect
def _logging(**_: Any) -> None:
    # Connected = Celery leaves logging alone (it would reset the root level to its own
    # --loglevel): the worker logs exactly like the API, JSON with redaction, LOG_LEVEL.
    configure_logging(settings.log_level, settings.log_format)


@worker_ready.connect
def _on_ready(sender: Any = None, **_: Any) -> None:
    # sender: Celery's WorkController for this node ("celery@<host>")
    worker.ready(sender.hostname if sender is not None else None)


@worker_shutdown.connect
def _on_shutdown(**_: Any) -> None:
    worker.shutdown()
