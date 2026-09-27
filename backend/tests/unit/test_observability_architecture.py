"""Architecture rules for observability.

1. Langfuse and OpenTelemetry are used only inside app/observability; the Langfuse SDK
   only in langfuse_tracer.py. Business logic (services, llm, analysis, ML) never
   imports observability at all; the agent layer only through the neutral interface.
2. Tracing cannot become a workflow failure: every public trace method is guarded, and
   the graph calls tracing only through guarded helpers.
3. Content cannot enter telemetry: the trace interface carries no question/prompt/row
   fields, and the Langfuse adapter never sets observation input/output.
"""

import ast
import dataclasses
import inspect
from pathlib import Path

import pytest

import app
from app.llm.structured import LLMCallStart
from app.observability import langfuse_tracer
from app.observability.base import WorkflowTraceStart
from app.observability.langfuse_tracer import LangfuseWorkflowTrace

APP_DIR = Path(app.__file__).parent
ALL_MODULES = sorted(APP_DIR.rglob("*.py"))
OBSERVABILITY = APP_DIR / "observability"


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _rel(path: Path) -> str:
    return path.relative_to(APP_DIR.parent).as_posix()


def _users(prefix: str) -> set[str]:
    return {
        _rel(p)
        for p in ALL_MODULES
        if any(n == prefix or n.startswith(prefix + ".") for n in _imports(p))
    }


def test_the_langfuse_sdk_is_confined_to_one_module() -> None:
    assert _users("langfuse") == {"app/observability/langfuse_tracer.py"}
    assert _users("app.observability.langfuse_tracer") == {"app/observability/factory.py"}


def test_opentelemetry_is_confined_to_the_observability_package() -> None:
    assert all(u.startswith("app/observability/") for u in _users("opentelemetry"))


def test_business_logic_never_depends_on_observability() -> None:
    users = _users("app.observability")
    allowed = {
        "app/agents/observation.py",  # the agent layer's only tracing contact (guarded)
        "app/agents/nodes.py",  # WorkflowContext fields (protocol types, no-op defaults)
        "app/agents/workflow.py",  # wiring
        "app/workers/runner.py",  # hands the worker's tracer to the workflow (protocol type)
        "app/workers/worker.py",  # worker process wiring (builds the tracer)
    }
    assert {u for u in users if not u.startswith("app/observability/")} == allowed
    for module in ("app/agents/nodes.py", "app/agents/workflow.py", "app/workers/runner.py"):
        imported = _imports(APP_DIR.parent / module)
        assert "app.observability.langfuse_tracer" not in imported
        assert "app.observability.factory" not in imported


def test_every_public_trace_method_is_guarded() -> None:
    public = [
        name
        for name, member in inspect.getmembers(LangfuseWorkflowTrace, inspect.isfunction)
        if not name.startswith("_")
    ]
    assert set(public) == {
        "start_node", "end_node", "event", "llm_call_started", "llm_call_finished", "finish",
    }  # fmt: skip
    for name in public:
        assert hasattr(getattr(LangfuseWorkflowTrace, name), "__wrapped__"), name


def test_nodes_call_tracing_only_through_guarded_helpers() -> None:
    source = (APP_DIR / "agents" / "nodes.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    direct = [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "trace"
    ]
    assert direct == []  # no runtime.context.trace.<method>() calls
    assert "observe_node_start" in source
    assert "observe_node_end" in source


def test_the_adapter_never_sends_observation_input_or_output() -> None:
    tree = ast.parse(inspect.getsource(langfuse_tracer))
    keywords = {
        kw.arg for node in ast.walk(tree) if isinstance(node, ast.Call) for kw in node.keywords
    }
    assert "input" not in keywords
    assert "output" not in keywords
    assert "mask" in keywords  # the SDK-level mask is always installed
    assert "should_export_span" in keywords  # only our own spans are exported
    assert "tracer_provider" in keywords  # never the process-global provider


@pytest.mark.parametrize(
    ("cls", "fields"),
    [
        (
            WorkflowTraceStart,
            {
                "workflow_id",
                "user_id",
                "dataset_id",
                "requested_version_id",
                "request_id",
                "job_id",
            },
        ),
        (
            LLMCallStart,
            {"task", "provider", "model", "prompt_version", "attempt", "max_output_tokens"},
        ),
    ],
)
def test_trace_inputs_carry_no_content(cls: type, fields: set[str]) -> None:
    assert {f.name for f in dataclasses.fields(cls)} == fields
