"""Langfuse implementation of the tracing interface (Langfuse Python SDK v4).

The only module that imports ``langfuse``. Design:

* **Isolated OpenTelemetry pipeline.** The client gets its own ``TracerProvider``
  (the process-global one is untouched, so other libraries' spans are never picked up)
  and ``should_export_span=is_langfuse_span``: only spans created here are exported, not
  generic GenAI auto-instrumentation spans (which may carry prompts).
* **Metadata only.** Observations never get ``input``/``output``; metadata goes through
  ``safe_metadata``; the SDK ``mask`` hook filters again (defence in depth).
* **One trace per workflow.** The trace id is derived from ``workflow_id``
  (``create_trace_id(seed=...)``), so the id is stable and searchable. Trace-level
  attributes (user id, workflow id, dataset ids, and at the end status, route and the
  MLflow run id) are set with ``propagate_attributes``, re-entered at every
  observation so they do not depend on thread/context propagation inside LangGraph.
* **Never raises, never blocks.** Spans are exported by the SDK's background batch
  processor (bounded by ``LANGFUSE_TIMEOUT_SECONDS``); no request waits for Langfuse.
  Every method is guarded: the first SDK failure is logged (exception type only) and
  the trace stops recording; the workflow is unaffected.
"""

import functools
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal, cast

from langfuse import Langfuse, is_langfuse_span, propagate_attributes
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter

from app.llm.structured import LLMCallRecord, LLMCallStart
from app.observability.base import (
    NOOP_TRACE,
    Metadata,
    NodeStatus,
    WorkflowTrace,
    WorkflowTraceStart,
)
from app.observability.errors import error_category
from app.observability.redaction import mask_payload, safe_metadata

logger = logging.getLogger(__name__)

TRACE_NAME = "ai-data-analyst.workflow"
SERVICE_NAME = "ai-data-analyst-api"
TRACE_TAG = "ai-data-analyst"
_NODE_TYPES: dict[str, Literal["span", "tool", "guardrail"]] = {
    "analysis_executor": "tool",
    "ml_trainer": "tool",
    "analysis_validator": "guardrail",
    "ml_validator": "guardrail",
}
_REPAIRABLE_TASKS = {"plan": "planner_repair", "ml_plan": "planner_repair"}


def _guarded[F: Callable[..., Any]](method: F) -> F:
    @functools.wraps(method)
    def wrapper(self: "LangfuseWorkflowTrace", *args: Any, **kwargs: Any) -> Any:
        if self._broken:
            return None
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:  # observability must never fail the workflow
            self._broken = True
            logger.warning(
                "observability_error",
                extra={
                    "backend": "langfuse",
                    "operation": method.__name__,
                    "error_type": type(exc).__name__,
                },
            )
            return None

    return cast(F, wrapper)


def retry_kind(task: str, attempt: int) -> str:
    """Distinguish first calls from planner repairs and grounding regenerations."""
    if attempt <= 1:
        return "initial"
    if task == "report":
        return "grounding_regeneration"
    return _REPAIRABLE_TASKS.get(task, "retry")


def _trace_metadata(metadata: Mapping[str, Any]) -> dict[str, str]:
    # Trace-level (propagated) metadata values are strings in Langfuse.
    return {k: str(v) for k, v in safe_metadata(metadata).items() if v is not None}


class LangfuseWorkflowTrace:
    def __init__(self, client: Langfuse, start: WorkflowTraceStart) -> None:
        self._broken = False
        self._client = client
        self._nodes: dict[str, Any] = {}
        self._current: Any = None
        self._generation: Any = None
        self.trace_id: str | None = Langfuse.create_trace_id(seed=str(start.workflow_id))
        base = {
            "workflow_id": str(start.workflow_id),
            "dataset_id": str(start.dataset_id),
            "requested_version_id": str(start.requested_version_id)
            if start.requested_version_id
            else "latest",
            "request_id": start.request_id,
            "job_id": str(start.job_id) if start.job_id else None,
        }
        self._user_id = str(start.user_id)
        self._metadata = _trace_metadata(base)
        self._tags = [TRACE_TAG]
        with self._attributes():
            self._root = client.start_observation(
                trace_context={"trace_id": self.trace_id},
                name="workflow",
                as_type="agent",
                metadata=safe_metadata(base),
            )

    @contextmanager
    def _attributes(self) -> Iterator[None]:
        with propagate_attributes(
            user_id=self._user_id,
            trace_name=TRACE_NAME,
            tags=self._tags,
            metadata=self._metadata,
        ):
            yield

    @_guarded
    def start_node(self, name: str, metadata: Metadata) -> None:
        with self._attributes():
            node = self._root.start_observation(
                name=name,
                as_type=_NODE_TYPES.get(name, "span"),
                metadata=safe_metadata({**metadata, "node": name}),
            )
        self._nodes[name] = node
        self._current = node

    @_guarded
    def end_node(
        self, name: str, *, status: NodeStatus, error_code: str | None, metadata: Metadata
    ) -> None:
        node = self._nodes.pop(name, None)
        if self._current is node:
            self._current = None
        if node is None:
            return
        # A fatal error code wins; otherwise keep a non-fatal one the node reported
        # (e.g. REPORT_GROUNDING_FAILED on the narrative node).
        code = error_code or metadata.get("error_code")
        code = code if isinstance(code, str) else None
        node.update(
            metadata=safe_metadata(
                {
                    **metadata,
                    "status": status,
                    "error_code": code,
                    "error_category": error_category(code),
                }
            ),
            level="ERROR" if status == "error" else None,
            status_message=error_code,
        )
        node.end()

    @_guarded
    def event(self, name: str, metadata: Metadata) -> None:
        parent = self._current or self._root
        with self._attributes():
            parent.create_event(name=name, metadata=safe_metadata(metadata))

    @_guarded
    def llm_call_started(self, call: LLMCallStart) -> None:
        parent = self._current or self._root
        with self._attributes():
            self._generation = parent.start_observation(
                name=f"llm.{call.task}",
                as_type="generation",
                model=call.model,
                model_parameters={"max_output_tokens": call.max_output_tokens},
                metadata=safe_metadata(
                    {
                        "task": call.task,
                        "provider": call.provider,
                        "model": call.model,
                        "prompt_version": call.prompt_version,
                        "attempt": call.attempt,
                        "retry_kind": retry_kind(call.task, call.attempt),
                    }
                ),
            )

    @_guarded
    def llm_call_finished(self, record: LLMCallRecord) -> None:
        generation, self._generation = self._generation, None
        if generation is None:  # a call that was not announced: still record it
            with self._attributes():
                generation = (self._current or self._root).start_observation(
                    name=f"llm.{record.task}", as_type="generation", model=record.model
                )
        usage = {
            key: value
            for key, value in (
                ("input", record.usage.input),
                ("output", record.usage.output),
                ("total", record.usage.total),
            )
            if value is not None
        }
        failed = record.status == "error"
        generation.update(
            model=record.model,
            usage_details=usage or None,
            metadata=safe_metadata(
                {
                    "task": record.task,
                    "provider": record.provider,
                    "model": record.model,
                    "prompt_version": record.prompt_version,
                    "attempt": record.attempt,
                    "retry_kind": retry_kind(record.task, record.attempt),
                    "status": record.status,
                    "error_code": record.error_code,
                    "error_category": error_category(record.error_code),
                    "latency_ms": record.latency_ms,
                }
            ),
            level="ERROR" if failed else None,
            status_message=record.error_code,
        )
        generation.end()

    @_guarded
    def finish(self, *, status: str, error_code: str | None, metadata: Metadata) -> None:
        final = safe_metadata(
            {
                **metadata,
                "status": status,
                "error_code": error_code,
                "error_category": error_category(error_code),
            }
        )
        self._metadata = {**self._metadata, **_trace_metadata(final)}
        self._tags = [TRACE_TAG, f"status:{status}"] + (
            [f"route:{final['route']}"] if final.get("route") else []
        )
        level: Literal["ERROR"] | None = None if status == "succeeded" else "ERROR"
        with self._attributes():
            # Carries the final trace-level metadata (status, route, MLflow run id, ...).
            self._root.create_event(name="workflow.result", metadata=final, level=level)
        self._root.update(metadata=final, level=level, status_message=error_code)
        self._root.end()


class LangfuseTracer:
    name = "langfuse"

    def __init__(
        self,
        *,
        public_key: str,
        secret_key: str,
        base_url: str,
        environment: str,
        release: str,
        timeout_seconds: int,
        sample_rate: float,
        span_exporter: SpanExporter | None = None,
    ) -> None:
        self._client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            timeout=timeout_seconds,
            environment=environment,
            release=release,
            sample_rate=sample_rate,
            mask=mask_payload,
            should_export_span=is_langfuse_span,
            tracer_provider=TracerProvider(
                resource=Resource.create({"service.name": SERVICE_NAME, "service.version": release})
            ),
            span_exporter=span_exporter,
        )

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        try:
            return LangfuseWorkflowTrace(self._client, start)
        except Exception as exc:
            logger.warning(
                "observability_error",
                extra={
                    "backend": "langfuse",
                    "operation": "start_workflow",
                    "error_type": type(exc).__name__,
                },
            )
            return NOOP_TRACE

    def flush(self) -> None:
        """Tests and tools only: blocks until queued spans are exported (or time out)."""
        self._safe_call("flush", self._client.flush)

    def shutdown(self) -> None:
        self._safe_call("shutdown", self._client.shutdown)

    @staticmethod
    def _safe_call(operation: str, call: Callable[[], None]) -> None:
        try:
            call()
        except Exception as exc:
            logger.warning(
                "observability_error",
                extra={
                    "backend": "langfuse",
                    "operation": operation,
                    "error_type": type(exc).__name__,
                },
            )
