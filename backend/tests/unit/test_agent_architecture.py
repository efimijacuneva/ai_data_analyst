"""Architecture rules for the agent layer, checked statically and at runtime.

1. The agent layer is not a second data-access layer: no DuckDB, pyarrow, storage,
   compiler, executor or database imports. Data is reached only through the tools,
   and analysis only through AnalysisEngine.
2. The planner produces an AnalysisPlan, never SQL.
3. No SQL text exists anywhere in the agent layer.
"""

import ast
import re
import uuid
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from pydantic import ValidationError

import app.agents
from app.agents.planner import DeterministicPlanner, Planner
from app.agents.tools import (
    AGENT_TOOLS,
    AnalysisExecutionInput,
    EngineAnalysisExecutionTool,
)
from app.services.analysis.plan import AnalysisPlan
from tests.agent_fakes import REVENUE_BY_CATEGORY

AGENTS_DIR = Path(app.agents.__file__).parent
MODULES = sorted(p for p in AGENTS_DIR.glob("*.py") if p.name != "__init__.py")
# Wiring modules connect tools to services; everything else is pure agent logic.
WIRING = {"tools.py", "workflow.py"}

FORBIDDEN_EVERYWHERE = (
    "duckdb",
    "pyarrow",
    "boto3",
    "botocore",
    "app.services.analysis.compiler",
    "app.services.analysis.executor",
    "app.services.storage",
    "app.db",
    "subprocess",
    "os",
)
FORBIDDEN_IN_LOGIC = (
    *FORBIDDEN_EVERYWHERE,
    "sqlalchemy",
    "app.services.datasets",
    "app.services.analysis.service",
)
_SQL = re.compile(
    r"\b(SELECT|INSERT|UPDATE|DELETE|DROP|CREATE|COPY|ATTACH|PRAGMA)\b.+\b(FROM|INTO|TABLE|DATABASE)\b"
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_agent_modules_exist() -> None:
    assert {p.name for p in MODULES} >= {
        "state.py", "models.py", "planner.py", "tools.py", "nodes.py",
        "graph.py", "visualization.py", "report.py", "workflow.py",
    }  # fmt: skip


# Wiring may name the storage *interface* (to hand it to the services it constructs);
# it never calls it. Logic modules may not import it at all.
WIRING_ALLOWED = {"app.services.storage.base"}


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_agent_layer_is_not_a_data_access_layer(path: Path) -> None:
    wiring = path.name in WIRING
    forbidden = FORBIDDEN_EVERYWHERE if wiring else FORBIDDEN_IN_LOGIC
    violations = [
        name
        for name in _imports(path)
        if any(name == f or name.startswith(f + ".") for f in forbidden)
        and not (wiring and name in WIRING_ALLOWED)
    ]
    assert violations == [], f"{path.name} imports {violations}"


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_no_sql_text_in_the_agent_layer(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not _SQL.search(node.value), f"SQL-like text in {path.name}: {node.value!r}"


def test_no_dynamic_code_execution_in_the_agent_layer() -> None:
    for path in MODULES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec", "compile", "__import__"}, path.name


def test_planner_contract_returns_an_analysis_plan() -> None:
    assert get_type_hints(Planner.create_plan)["return"] is AnalysisPlan
    assert get_type_hints(DeterministicPlanner.create_plan)["return"] is AnalysisPlan


def test_only_the_executor_node_uses_the_execution_tool() -> None:
    source = (AGENTS_DIR / "nodes.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    users = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        and any(isinstance(n, ast.Attribute) and n.attr == "execution_tool" for n in ast.walk(fn))
    }
    assert users == {"analysis_executor"}


def test_execution_tool_delegates_to_analysis_engine_with_the_bound_owner() -> None:
    calls: list[dict[str, Any]] = []

    class SpyEngine:
        def run(self, **kwargs: Any) -> str:
            calls.append(kwargs)
            return "result"

    owner = uuid.uuid4()
    tool = EngineAnalysisExecutionTool(SpyEngine(), owner)  # type: ignore[arg-type]
    request = AnalysisExecutionInput(
        dataset_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        plan=AnalysisPlan.model_validate(REVENUE_BY_CATEGORY),
    )

    returned: object = tool(request)

    assert returned == "result"
    assert calls == [
        {
            "owner_id": owner,  # from the authenticated request, never from the input
            "dataset_id": request.dataset_id,
            "version_id": request.version_id,
            "plan": request.plan,
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"plan": {"sql": "DROP TABLE users"}},
        {"plan": "SELECT * FROM users"},
        {"plan": REVENUE_BY_CATEGORY, "sql": "SELECT 1"},
        {"plan": REVENUE_BY_CATEGORY, "owner_id": str(uuid.uuid4())},
    ],
)
def test_execution_tool_input_accepts_only_a_plan(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AnalysisExecutionInput.model_validate(
            {"dataset_id": str(uuid.uuid4()), "version_id": str(uuid.uuid4()), **payload}
        )


def test_tool_schemas_expose_no_sql_code_or_identity_fields() -> None:
    banned = {"sql", "query", "code", "python", "script", "owner_id", "user_id", "path", "key"}
    for tool in AGENT_TOOLS:
        schema = tool.input_model.model_json_schema()
        assert not banned & set(schema.get("properties", {})), tool.name
