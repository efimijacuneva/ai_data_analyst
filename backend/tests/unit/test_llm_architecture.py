"""Architecture rules for the LLM layer.

The invariant under test:

    LLM -> structured AnalysisPlan -> Pydantic validation -> schema-aware validation
        -> deterministic compiler -> parameterized SQL -> DuckDB sandbox

    LLM X-> SQL, Python, filesystem, database, S3, credentials, authorization

1. Provider SDKs are imported only by their provider modules; the factory is the only
   code that picks a provider; graph code depends on the LLMProvider protocol only.
2. Code that builds prompts or handles model output imports no data-access, storage,
   process or filesystem module.
3. Nothing a model can produce has a field for SQL, code, paths, identities or secrets;
   the provider interface has no tool-calling surface.
4. A model-produced plan reaches SQL only through the compiler, with values bound.
"""

import ast
import dataclasses
from pathlib import Path
from typing import get_type_hints

import pytest
from pydantic import BaseModel

import app
from app.agents.graph import state_types
from app.agents.outputs import NarrativeOutput, PlannerOutput, RouteDecision
from app.agents.planner import LLMPlanner
from app.llm.base import LLMProvider, StructuredRequest
from app.services.analysis.compiler import CompilerLimits, compile_plan
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.types import DatasetSchema

APP_DIR = Path(app.__file__).parent
ALL_MODULES = sorted(APP_DIR.rglob("*.py"))
LLM_FACING = sorted(
    [
        *(APP_DIR / "llm").rglob("*.py"),
        *(
            APP_DIR / "agents" / name
            for name in (
                "prompts.py", "routing.py", "planner.py", "ml_planner.py", "narrative.py",
                "grounding.py", "demo.py", "outputs.py",
            )
        ),
    ]
)  # fmt: skip
FORBIDDEN_FOR_LLM_CODE = (
    "duckdb", "pyarrow", "sqlalchemy", "psycopg", "boto3", "botocore", "subprocess",
    "os", "shutil", "pathlib", "socket", "app.db", "app.services.storage",
    "app.services.datasets", "app.services.analysis.compiler",
    "app.services.analysis.executor", "app.services.analysis.service", "app.core.security",
    "sklearn", "skops", "mlflow", "joblib", "app.services.ml.service", "app.services.ml.training",
    "app.services.ml.tracking", "app.services.ml.artifacts", "app.services.ml.estimators",
)  # fmt: skip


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


def _importers(prefix: str) -> set[str]:
    return {
        _rel(path)
        for path in ALL_MODULES
        if any(name == prefix or name.startswith(prefix + ".") for name in _imports(path))
    }


# --- 1. provider independence -----------------------------------------------------------------


def test_provider_sdks_are_confined_to_their_provider_modules() -> None:
    assert _importers("anthropic") == {"app/llm/providers/anthropic.py"}
    assert _importers("openai") == {"app/llm/providers/openai_compatible.py"}


def test_only_the_factory_selects_a_concrete_provider() -> None:
    assert _importers("app.llm.providers") == {"app/llm/factory.py"}
    # workflow.py builds per-run components; the worker builds one provider per process.
    assert _importers("app.llm.factory") == {"app/agents/workflow.py", "app/workers/worker.py"}


def test_only_config_and_factory_branch_on_the_configured_provider() -> None:
    users = set()
    for path in ALL_MODULES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "llm_provider"
                and isinstance(node.value, ast.Name)
                and node.value.id in {"settings", "self"}
            ):
                users.add(_rel(path))
    assert users == {"app/core/config.py", "app/llm/factory.py"}


@pytest.mark.parametrize("module", ["nodes.py", "graph.py", "state.py"])
def test_graph_code_depends_on_protocols_only(module: str) -> None:
    imports = _imports(APP_DIR / "agents" / module)
    assert not {n for n in imports if n.startswith(("app.llm.providers", "app.llm.factory"))}


# --- 2. no data access / side effects from LLM-facing code -------------------------------------


@pytest.mark.parametrize("path", LLM_FACING, ids=_rel)
def test_llm_facing_code_has_no_data_access_or_system_access(path: Path) -> None:
    violations = [
        name
        for name in _imports(path)
        if any(name == f or name.startswith(f + ".") for f in FORBIDDEN_FOR_LLM_CODE)
    ]
    assert violations == [], f"{_rel(path)} imports {violations}"


@pytest.mark.parametrize("path", LLM_FACING, ids=_rel)
def test_no_dynamic_code_execution(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__", "open"}


# --- 3. what a model can express ----------------------------------------------------------------

BANNED_FIELDS = {
    "sql", "query", "code", "python", "script", "command", "shell", "path", "file",
    "filename", "url", "endpoint", "user_id", "owner_id", "dataset_id", "version_id",
    "key", "s3_key", "api_key", "token", "password", "secret", "credential", "table",
    "database", "connection", "role", "scope", "node", "tool", "tools",
}  # fmt: skip


@pytest.mark.parametrize("output", [RouteDecision, PlannerOutput, NarrativeOutput])
def test_model_outputs_have_no_security_relevant_fields(output: type[BaseModel]) -> None:
    for model in state_types(output):
        if issubclass(model, BaseModel):
            assert model.model_config.get("extra") == "forbid", model
            assert not BANNED_FIELDS & set(model.model_fields), model


def test_the_plan_is_the_only_planning_output() -> None:
    assert get_type_hints(LLMPlanner.create_plan)["return"] is AnalysisPlan
    assert get_type_hints(PlannerOutput)["plan"] == AnalysisPlan | None


def test_the_provider_interface_has_no_tool_calling_surface() -> None:
    assert {f.name for f in dataclasses.fields(StructuredRequest)} == {
        "task", "system", "user", "schema_name", "json_schema", "max_output_tokens",
        "prompt_version",
    }  # fmt: skip
    members = {name for name in vars(LLMProvider) if not name.startswith("_")}
    assert members == {"name", "model", "complete"}


# --- 4. the only way from model output to SQL -------------------------------------------------

HOSTILE = "x'); DROP TABLE users; SELECT * FROM read_csv('/etc/passwd') --"


def test_model_values_reach_sql_only_as_bound_parameters() -> None:
    output = PlannerOutput.model_validate(
        {
            "decision": "plan",
            "plan": {
                "filters": [{"column": "region", "op": "eq", "value": HOSTILE}],
                "group_by": [{"column": "region"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
            "reason": None,
        },
        strict=True,
    )
    assert output.plan is not None
    schema = DatasetSchema.from_column_schema([{"name": "region", "dtype": "string"}])

    query = compile_plan(output.plan, schema, CompilerLimits(1000, 50, 50))

    assert HOSTILE not in query.sql
    assert HOSTILE in query.parameters.values()
    assert "DROP" not in query.sql
    assert "read_csv" not in query.sql
