"""Architecture rules for background jobs, checked statically.

1. The API never executes workflows: it creates jobs and publishes known tasks.
2. Celery tasks are a thin boundary: no analysis, ML, SQL or workflow internals; they call
   the runner, which calls the existing workflow.
3. User input selects a closed JobType, never a task name, function or module.
4. Task payloads are identifiers: nothing large or sensitive can enter them.
5. The jobs table has no column for content (questions, prompts, results, secrets).
"""

import ast
import inspect
from pathlib import Path

import pytest
from pydantic import BaseModel

import app
from app.db.models.job import Job
from app.schemas.jobs import JobCreate, JobRead
from app.workers import queue as queue_module
from app.workers import tasks as tasks_module

APP_DIR = Path(app.__file__).parent
ALL_MODULES = sorted(APP_DIR.rglob("*.py"))
WORKERS = APP_DIR / "workers"


def _rel(path: Path) -> str:
    return path.relative_to(APP_DIR.parent).as_posix()


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _uses(path: Path, prefixes: tuple[str, ...]) -> bool:
    return any(n == p or n.startswith(p + ".") for n in _imports(path) for p in prefixes)


def _calls(path: Path, attribute: str) -> int:
    return sum(
        1
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attribute
    )


WORKFLOW_EXECUTION = (
    "app.agents.workflow",
    "app.agents.graph",
    "app.agents.nodes",
    "app.workers.runner",
    "app.workers.tasks",
    "app.workers.worker",
)


@pytest.mark.parametrize("path", sorted((APP_DIR / "api").rglob("*.py")), ids=_rel)
def test_the_api_never_executes_workflows(path: Path) -> None:
    assert not _uses(path, WORKFLOW_EXECUTION), _rel(path)
    assert not _uses(path, ("app.llm", "app.observability")), _rel(path)


def test_the_api_process_only_publishes() -> None:
    main = APP_DIR / "main.py"
    assert not _uses(main, WORKFLOW_EXECUTION)
    assert _uses(main, ("app.workers.queue",))


def test_only_the_queue_publishes_messages() -> None:
    publishers = {
        _rel(p) for p in ALL_MODULES if _calls(p, "send_task") or _calls(p, "apply_async")
    }
    assert publishers == {"app/workers/queue.py"}


def test_only_the_tasks_module_registers_celery_tasks() -> None:
    registrars = {_rel(p) for p in ALL_MODULES if _calls(p, "task")}
    assert registrars == {"app/workers/tasks.py"}


TASK_FORBIDDEN = (
    "duckdb",
    "pyarrow",
    "pandas",
    "sklearn",
    "mlflow",
    "sqlalchemy",
    "app.services.analysis",
    "app.services.ml",
    "app.services.datasets",
    "app.agents",
    "app.llm",
    "app.db.repositories",
)


def test_celery_tasks_hold_no_business_logic() -> None:
    path = WORKERS / "tasks.py"
    assert not _uses(path, TASK_FORBIDDEN), sorted(_imports(path))
    # the task functions do one thing: hand the id to execute()
    source = inspect.getsource(tasks_module.register_tasks)
    assert source.count("execute(self, runtime, JobType.") == 2


def test_the_runner_reaches_analysis_and_ml_only_through_the_workflow() -> None:
    path = WORKERS / "runner.py"
    assert not _uses(
        path,
        ("duckdb", "sklearn", "mlflow", "app.services.analysis", "app.services.ml.service"),
    )
    assert _uses(path, ("app.agents.workflow",))


FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "getattr", "import_module"}


@pytest.mark.parametrize("path", sorted(WORKERS.glob("*.py")), ids=_rel)
def test_no_dynamic_dispatch_in_the_worker(path: Path) -> None:
    assert not _uses(path, ("importlib", "pickle", "subprocess"))
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else None
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
            assert name not in FORBIDDEN_CALLS, (_rel(path), name)
            assert attr not in FORBIDDEN_CALLS, (_rel(path), attr)


def test_user_input_selects_a_closed_enum_not_a_task() -> None:
    fields = JobCreate.model_fields
    assert set(fields) == {"job_type", "question", "version_id"}
    annotation = fields["job_type"].annotation
    assert isinstance(annotation, type)
    assert [member.value for member in annotation] == ["analysis", "ml"]


def test_the_task_payload_is_the_job_id_only() -> None:
    signature = inspect.signature(queue_module.task_arguments)
    assert list(signature.parameters) == ["job_id"]
    source = inspect.getsource(queue_module.CeleryJobQueue.enqueue)
    assert "args=task_arguments(job_id)" in source
    assert "kwargs" not in source


CONTENT_WORDS = (
    "question", "prompt", "completion", "answer", "narrative", "rows", "data", "plan",
    "sql", "password", "token", "secret", "api_key", "credential", "frame", "artifact",
)  # fmt: skip


def test_the_jobs_table_cannot_hold_content() -> None:
    columns = set(Job.__table__.columns.keys())
    for column in columns:
        assert not set(column.split("_")) & set(CONTENT_WORDS), column


def test_the_api_exposes_no_internal_references() -> None:
    exposed = set(JobRead.model_fields)
    assert not exposed & {"celery_task_id", "worker_hostname", "result_reference", "request_id"}
    assert issubclass(JobRead, BaseModel)


def test_every_process_can_import_the_application() -> None:
    # The Celery CLI drops the working directory from sys.path after loading -A; ML
    # training children (forkserver) then import app.* by name. Found in a live run.
    dockerfile = (APP_DIR.parent / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV PYTHONPATH=/app" in dockerfile
