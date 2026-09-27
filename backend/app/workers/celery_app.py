"""Celery configuration shared by the API (producer) and the worker (consumer).

Celery is only the execution mechanism: task messages carry a job id, the job's state
lives in PostgreSQL, results in object storage. So there is no result backend, and the
settings favour safety over throughput:

* JSON only, in both directions: no pickle, no arbitrary objects in messages.
* ``acks_late`` + prefetch 1: a message is removed from Redis only after its task ran, so
  a worker that dies mid-job does not lose the message (redelivery is safe: the job can
  be claimed once). The Redis visibility timeout exceeds the job hard limit, so a running
  job is not redelivered while it is still running.
* No autodiscovery: the worker registers exactly the tasks in ``TASK_NAMES``.
* Threads pool: the workflow already runs in threads inside the API, and ML training
  starts its own killable process, which a daemonic prefork child cannot do. Time limits
  are therefore enforced by the job runner (soft, at node boundaries) and by
  reconciliation (hard), not by Celery's prefork-only limits. See docs/jobs.md.
"""

from celery import Celery
from kombu import Exchange, Queue

from app.core.config import Settings
from app.db.models.job import JobType

ANALYSIS_QUEUE = "analysis"
ML_QUEUE = "ml"
# User input selects a JobType (a closed enum); only this table turns it into a task.
TASK_NAMES: dict[JobType, str] = {
    JobType.ANALYSIS: "jobs.run_analysis",
    JobType.ML: "jobs.run_ml",
}
QUEUES: dict[JobType, str] = {JobType.ANALYSIS: ANALYSIS_QUEUE, JobType.ML: ML_QUEUE}
BROKER_CONNECT_TIMEOUT_SECONDS = 3
# Past the hard limit plus reconciliation slack: a running job's message stays invisible.
VISIBILITY_MARGIN_SECONDS = 600


def build_celery_app(settings: Settings, *, broker_url: str | None = None) -> Celery:
    """``broker_url`` overrides the configured one (tests use ``memory://``)."""
    url = broker_url or (
        settings.celery_broker_url.get_secret_value() if settings.celery_broker_url else None
    )
    if url is None:
        raise ValueError("CELERY_BROKER_URL is not configured")
    app = Celery("ai_data_analyst", set_as_current=False)
    app.conf.update(
        broker_url=url,
        broker_connection_timeout=BROKER_CONNECT_TIMEOUT_SECONDS,
        broker_connection_retry_on_startup=True,
        broker_transport_options={
            "visibility_timeout": settings.celery_task_time_limit + VISIBILITY_MARGIN_SECONDS
        },
        # One quick reconnect (a restarted Redis leaves stale pooled connections), then give
        # up: the job is durable and reconciliation publishes it later.
        task_publish_retry=True,
        task_publish_retry_policy={
            "max_retries": 1,
            "interval_start": 0,
            "interval_step": 0.5,
            "interval_max": 0.5,
        },
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        result_accept_content=["json"],
        task_ignore_result=True,
        result_backend=None,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        # One direct exchange per queue: a message reaches exactly the queue of its job type.
        task_queues=[
            Queue(name, Exchange(name, type="direct"), routing_key=name) for name in QUEUES.values()
        ],
        task_default_queue=ANALYSIS_QUEUE,
        task_create_missing_queues=False,
        task_routes={TASK_NAMES[t]: {"queue": QUEUES[t]} for t in JobType},
        worker_pool="threads",
        worker_concurrency=settings.celery_worker_concurrency,
        worker_hijack_root_logger=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        timezone="UTC",
        enable_utc=True,
    )
    return app
