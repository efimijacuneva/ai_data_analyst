"""Architecture rules for the ML engine (Phase 7).

LLM = intent + constrained MLPlan + explanation of facts.
Deterministic code = data preparation, training, evaluation, inference.

1. scikit-learn, skops, MLflow and joblib are imported only inside app/services/ml.
2. The agent layer reaches ML only through the owner-bound tool (MLService); graph
   logic never imports the trainer, estimators, tracking or artifact modules.
3. No pickle-family loading, no dynamic imports or code execution, no MLflow fluent
   API (global run state) anywhere in the application.
4. Nothing a model produces (MLPlan and its tree) can carry code, class names, paths,
   hyperparameters, identities or secrets; the model registry is a closed allowlist.
5. Every trained-model read is owner-scoped.
"""

import ast
import inspect
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

import app
from app.agents.graph import state_types
from app.agents.outputs import MLPlannerOutput
from app.db.repositories.ml_models import MLModelRepository
from app.services.ml.estimators import MODEL_REGISTRY
from app.services.ml.plan import FAMILIES, MLPlan, ModelFamily

APP_DIR = Path(app.__file__).parent
ML_DIR = APP_DIR / "services" / "ml"
ALL_MODULES = sorted(APP_DIR.rglob("*.py"))
AGENT_MODULES = sorted((APP_DIR / "agents").glob("*.py"))
ML_LIBRARIES = ("sklearn", "skops", "mlflow", "joblib", "threadpoolctl")
ML_INTERNALS = (
    "app.services.ml.training", "app.services.ml.estimators", "app.services.ml.isolation",
    "app.services.ml.tracking", "app.services.ml.artifacts", "app.services.ml.preparation",
    "app.services.ml.metrics",
)  # fmt: skip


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


def _uses(path: Path, prefixes: tuple[str, ...]) -> bool:
    return any(n == p or n.startswith(p + ".") for n in _imports(path) for p in prefixes)


def test_ml_libraries_are_confined_to_the_ml_service() -> None:
    users = {_rel(p) for p in ALL_MODULES if _uses(p, ML_LIBRARIES)}

    assert users
    assert all(u.startswith("app/services/ml/") for u in users), users


WIRING = {"tools.py", "workflow.py"}


@pytest.mark.parametrize("path", AGENT_MODULES, ids=lambda p: p.name)
def test_agent_layer_never_trains_directly(path: Path) -> None:
    assert not _uses(path, ML_LIBRARIES), path.name
    # Wiring may name the tracker *interface* to hand it to MLService; nothing else.
    internals = tuple(
        m for m in ML_INTERNALS if not (path.name in WIRING and m.endswith(".tracking"))
    )
    assert not _uses(path, internals), path.name
    if _uses(path, ("app.services.ml.service", "app.services.ml.tracking")):
        assert path.name in WIRING


FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_MODULES = ("pickle", "cloudpickle", "dill", "importlib", "marshal", "shelve")


@pytest.mark.parametrize("path", ALL_MODULES, ids=_rel)
def test_no_unsafe_deserialisation_or_dynamic_code(path: Path) -> None:
    assert not _uses(path, FORBIDDEN_MODULES), _rel(path)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALLS, _rel(path)
        if isinstance(node, ast.Attribute) and node.attr in {"load", "loads"}:
            owner = node.value
            name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
            assert name not in {"pickle", "joblib", "cloudpickle", "torch"}, _rel(path)


def test_models_are_loaded_only_through_the_verified_loader() -> None:
    loaders = []
    for path in ALL_MODULES:
        source = path.read_text(encoding="utf-8")
        if "skops.io.load" in source or "mlflow.sklearn.load_model" in source:
            loaders.append(_rel(path))
    assert loaders == ["app/services/ml/artifacts.py"]


def test_mlflow_fluent_api_is_not_used() -> None:
    fluent = ("mlflow.start_run", "mlflow.log_", "mlflow.set_tracking_uri", "mlflow.autolog")
    for path in ALL_MODULES:
        source = path.read_text(encoding="utf-8")
        assert not any(call in source for call in fluent), _rel(path)


def test_the_ml_package_has_no_getattr_lookups_by_name() -> None:
    for path in ML_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"getattr", "globals", "locals", "vars"}, path.name


BANNED_FIELDS = {
    "code", "python", "script", "sql", "query", "path", "file", "filename", "url", "module",
    "import", "class_name", "estimator", "params", "hyperparameters", "kwargs", "command",
    "user_id", "owner_id", "dataset_id", "version_id", "model_id", "run_id", "artifact",
    "key", "secret", "token", "password", "credential",
}  # fmt: skip


@pytest.mark.parametrize("root", [MLPlan, MLPlannerOutput])
def test_llm_producible_ml_structures_cannot_carry_code_paths_or_identities(
    root: type[BaseModel],
) -> None:
    for model in state_types(root):
        if issubclass(model, BaseModel):
            assert model.model_config.get("extra") == "forbid", model
            assert not BANNED_FIELDS & set(model.model_fields), model


def test_model_registry_is_a_closed_allowlist_of_sklearn_classes() -> None:
    literal_values = {v for part in typing.get_args(ModelFamily) for v in typing.get_args(part)}

    assert set(MODEL_REGISTRY) == literal_values
    assert set(MODEL_REGISTRY) == {f for families in FAMILIES.values() for f in families}
    for spec in MODEL_REGISTRY.values():
        assert inspect.isclass(spec.estimator)
        assert spec.estimator.__module__.startswith("sklearn.")


def test_every_model_read_is_owner_scoped() -> None:
    for name, method in inspect.getmembers(MLModelRepository, inspect.isfunction):
        if name.startswith("_") or name == "add":
            continue
        assert "owner_id" in inspect.signature(method).parameters, name


def test_training_process_has_no_network_or_storage_access() -> None:
    for module in ("training.py", "estimators.py", "metrics.py", "preparation.py", "isolation.py"):
        path = ML_DIR / module
        assert not _uses(
            path,
            ("mlflow", "boto3", "botocore", "requests", "httpx", "sqlalchemy", "app.db",
             "app.services.storage", "socket", "urllib"),
        ), module  # fmt: skip
