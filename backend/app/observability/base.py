"""Provider-neutral tracing interface for LLM/agent workflows.

The workflow depends on these protocols, never on Langfuse. One ``WorkflowTrace`` per
workflow run; it receives metadata events from three places that already exist:

* ``AnalysisWorkflow.run``  - start and finish (status, route, MLflow run id, ...);
* the graph's node wrapper   - node start/end (status, error category, attempt);
* ``LLMCallRecorder``        - LLM call start/finish (it is an ``LLMCallListener``).

Contract for every implementation: **never raise** and never block on the network.
Tracing observes the workflow; it is not part of its correctness path. Everything a
trace receives is metadata (identifiers, codes, counts, timings); implementations send
it through ``redaction.safe_metadata`` and never receive questions, prompts,
completions, dataset rows or predictions.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from app.llm.structured import LLMCallListener, LLMCallRecord, LLMCallStart

SafeValue = str | int | float | bool | None
Metadata = Mapping[str, SafeValue]
NodeStatus = Literal["ok", "error"]


@dataclass(frozen=True)
class WorkflowTraceStart:
    workflow_id: uuid.UUID
    user_id: uuid.UUID  # internal id, never an email
    dataset_id: uuid.UUID
    requested_version_id: uuid.UUID | None
    request_id: str | None
    job_id: uuid.UUID | None = None  # the background job running this workflow


class WorkflowTrace(LLMCallListener, Protocol):
    trace_id: str | None

    def start_node(self, name: str, metadata: Metadata) -> None: ...

    def end_node(
        self, name: str, *, status: NodeStatus, error_code: str | None, metadata: Metadata
    ) -> None: ...

    def event(self, name: str, metadata: Metadata) -> None: ...

    def finish(self, *, status: str, error_code: str | None, metadata: Metadata) -> None: ...


class Tracer(Protocol):
    name: str

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace: ...

    def shutdown(self) -> None: ...


class NoopTrace:
    """Tracing disabled: every method does nothing."""

    trace_id: str | None = None

    def start_node(self, name: str, metadata: Metadata) -> None:
        return None

    def end_node(
        self, name: str, *, status: NodeStatus, error_code: str | None, metadata: Metadata
    ) -> None:
        return None

    def event(self, name: str, metadata: Metadata) -> None:
        return None

    def llm_call_started(self, call: LLMCallStart) -> None:
        return None

    def llm_call_finished(self, record: LLMCallRecord) -> None:
        return None

    def finish(self, *, status: str, error_code: str | None, metadata: Metadata) -> None:
        return None


class NoopTracer:
    name = "disabled"

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        return NOOP_TRACE

    def shutdown(self) -> None:
        return None


NOOP_TRACE = NoopTrace()
NOOP_TRACER = NoopTracer()
