"""Test helpers for observability: the real Langfuse tracer with an in-memory exporter,
a recording fake trace, and a tiny local HTTP server that plays a broken Langfuse.

Nothing here talks to a real Langfuse server or the internet.
"""

import contextlib
import http.server
import json
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.llm.structured import LLMCallRecord, LLMCallStart
from app.observability.base import Metadata, NodeStatus, WorkflowTrace, WorkflowTraceStart
from app.observability.langfuse_tracer import LangfuseTracer

TEST_SECRET_KEY = "sk-lf-test-SECRET-do-not-export-0123456789"


def memory_tracer(
    base_url: str = "http://127.0.0.1:9",
) -> tuple[LangfuseTracer, InMemorySpanExporter]:
    """The production tracer class, exporting into memory (a unique key per tracer:
    the SDK shares one pipeline per public key)."""
    exporter = InMemorySpanExporter()
    tracer = LangfuseTracer(
        public_key=f"pk-lf-test-{uuid.uuid4().hex}",
        secret_key=TEST_SECRET_KEY,
        base_url=base_url,
        environment="test",
        release="0.1.0",
        timeout_seconds=1,
        sample_rate=1.0,
        span_exporter=exporter,
    )
    return tracer, exporter


def http_tracer(base_url: str) -> LangfuseTracer:
    """The production tracer class exporting over HTTP to ``base_url``."""
    return LangfuseTracer(
        public_key=f"pk-lf-test-{uuid.uuid4().hex}",
        secret_key=TEST_SECRET_KEY,
        base_url=base_url,
        environment="test",
        release="0.1.0",
        timeout_seconds=1,
        sample_rate=1.0,
    )


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start_ns: int
    end_ns: int
    attributes: dict[str, Any]

    @property
    def metadata(self) -> dict[str, Any]:
        prefix = "langfuse.observation.metadata."
        return {k[len(prefix) :]: v for k, v in self.attributes.items() if k.startswith(prefix)}

    @property
    def trace_metadata(self) -> dict[str, Any]:
        prefix = "langfuse.trace.metadata."
        return {k[len(prefix) :]: v for k, v in self.attributes.items() if k.startswith(prefix)}

    @property
    def type(self) -> str:
        return str(self.attributes.get("langfuse.observation.type"))


def exported(tracer: LangfuseTracer, exporter: InMemorySpanExporter) -> list[Span]:
    tracer.flush()
    return [_span(s) for s in exporter.get_finished_spans()]


def _span(span: ReadableSpan) -> Span:
    assert span.context is not None
    return Span(
        name=span.name,
        trace_id=format(span.context.trace_id, "032x"),
        span_id=format(span.context.span_id, "016x"),
        parent_id=format(span.parent.span_id, "016x") if span.parent else None,
        start_ns=span.start_time or 0,
        end_ns=span.end_time or 0,
        attributes=dict(span.attributes or {}),
    )


def everything_exported(spans: list[Span]) -> str:
    """Every exported name, attribute key and value as one string (for privacy checks)."""
    return json.dumps([[s.name, s.attributes] for s in spans], default=str)


@dataclass
class RecordingTrace:
    """An in-memory WorkflowTrace that records every call (no SDK)."""

    trace_id: str | None = "recording"
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def start_node(self, name: str, metadata: Metadata) -> None:
        self.calls.append(("start_node", (name, dict(metadata))))

    def end_node(
        self, name: str, *, status: NodeStatus, error_code: str | None, metadata: Metadata
    ) -> None:
        self.calls.append(("end_node", (name, status, error_code, dict(metadata))))

    def event(self, name: str, metadata: Metadata) -> None:
        self.calls.append(("event", (name, dict(metadata))))

    def llm_call_started(self, call: LLMCallStart) -> None:
        self.calls.append(("llm_started", call))

    def llm_call_finished(self, record: LLMCallRecord) -> None:
        self.calls.append(("llm_finished", record))

    def finish(self, *, status: str, error_code: str | None, metadata: Metadata) -> None:
        self.calls.append(("finish", (status, error_code, dict(metadata))))


@dataclass
class RecordingTracer:
    name: str = "recording"
    traces: list[RecordingTrace] = field(default_factory=list)
    starts: list[WorkflowTraceStart] = field(default_factory=list)

    def start_workflow(self, start: WorkflowTraceStart) -> WorkflowTrace:
        self.starts.append(start)
        trace = RecordingTrace()
        self.traces.append(trace)
        return trace

    def shutdown(self) -> None:
        return None


class _BrokenLangfuse(http.server.BaseHTTPRequestHandler):
    mode = "unauthorized"
    requests: list[dict[str, Any]] = []  # noqa: RUF012 - reset per server

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        if self.mode == "slow":
            time.sleep(3)
        status, body = {
            "unauthorized": (401, b'{"message": "Invalid credentials"}'),
            "error": (500, b"internal error"),
            "malformed": (200, b"\x00\xffnot-a-protobuf-or-json{{"),
            "slow": (200, b"{}"),
        }[self.mode]
        self.send_response(status)
        self.end_headers()
        with contextlib.suppress(OSError):  # the client may have given up (timeout)
            self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # keep test output clean
        return None


@contextmanager
def broken_langfuse(mode: str) -> Iterator[tuple[str, type[_BrokenLangfuse]]]:
    handler = type("Handler", (_BrokenLangfuse,), {"mode": mode, "requests": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()
