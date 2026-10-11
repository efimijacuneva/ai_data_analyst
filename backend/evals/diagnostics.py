"""Planning diagnostics for evaluation records: why each planning attempt was rejected.

The workflow keeps only the last attempt's issues. The evaluation records every attempt's by
wrapping the planners: attempt n + 1's request carries attempt n's issues as feedback, and the
final state holds the last attempt's. Each issue is reduced to the attempt, the stage (the
model's answer had the wrong structure, or a well-formed plan broke the dataset's rules), the
field path and the rule code. Messages are dropped, and a path keeps only names from the
planners' output schemas and list positions (a key the model invented becomes ``*``), so no
text of a rejected answer reaches a record.
"""

import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from app.agents.ml_planner import MLPlanner, MLPlanningRequest
from app.agents.models import PlanIssueModel
from app.agents.outputs import MLPlannerOutput, PlannerOutput
from app.agents.planner import Planner, PlanningRequest
from app.agents.state import WorkflowState
from app.services.analysis.plan import AnalysisPlan
from app.services.ml.plan import MLPlan
from evals.store import PlanIssue

_PLAN_TASKS = frozenset({"plan", "ml_plan"})
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SEGMENTS = re.compile(r"[.\[\]]+")
MAX_PATH_LENGTH = 200


class PlanningLog:
    """The feedback each planning attempt of one case received (from the wrapped planners)."""

    def __init__(self) -> None:
        self.feedback: dict[int, tuple[PlanIssueModel, ...]] = {}

    def planner(self, inner: Planner) -> Planner:
        return _LoggedPlanner(inner, self)

    def ml_planner(self, inner: MLPlanner | None) -> MLPlanner | None:
        return None if inner is None else _LoggedMLPlanner(inner, self)


class _LoggedPlanner:
    def __init__(self, inner: Planner, log: PlanningLog) -> None:
        self._inner = inner
        self._log = log
        self.name = inner.name

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        self._log.feedback[request.attempt] = request.feedback
        return self._inner.create_plan(request)


class _LoggedMLPlanner:
    def __init__(self, inner: MLPlanner, log: PlanningLog) -> None:
        self._inner = inner
        self._log = log
        self.name = inner.name

    def create_plan(self, request: MLPlanningRequest) -> MLPlan:
        self._log.feedback[request.attempt] = request.feedback
        return self._inner.create_plan(request)


def plan_issues(state: WorkflowState, log: PlanningLog | None) -> list[PlanIssue]:
    """Every rejected planning attempt's issues: attempt n's from the feedback attempt n + 1
    received, the last attempt's from the final state."""
    rejected: dict[int, Iterable[PlanIssueModel]] = {
        attempt - 1: feedback
        for attempt, feedback in (log.feedback.items() if log is not None else ())
        if attempt > 1
    }
    last = state.validation_result
    if last is not None and not last.valid:
        rejected[last.attempt] = last.issues
    unusable_answers = {
        call.attempt for call in state.llm_calls if call.task in _PLAN_TASKS and call.error_code
    }
    return [
        PlanIssue(
            attempt=attempt,
            stage="answer" if attempt in unusable_answers else "validation",
            path=safe_path(issue.path),
            code=safe_code(issue.code),
        )
        for attempt in sorted(rejected)
        for issue in rejected[attempt]
    ]


def safe_path(path: str) -> str:
    """The path with schema field names and list positions only (dots between them)."""
    names = _schema_names()
    parts = [part for part in _SEGMENTS.split(path) if part]
    return ".".join(p if p.isdigit() or p in names else "*" for p in parts)[:MAX_PATH_LENGTH]


def safe_code(code: str) -> str:
    """A validation rule code, or ``other`` for anything that is not a plain identifier."""
    return code if _CODE.fullmatch(code) else "other"


@lru_cache(maxsize=1)
def _schema_names() -> frozenset[str]:
    """Every property name and constant (e.g. a union's tag) of the planners' output schemas."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    names.update(value)
                elif key == "const" and isinstance(value, str):
                    names.add(value)
                elif key == "enum" and isinstance(value, list):
                    names.update(v for v in value if isinstance(v, str))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(PlannerOutput.model_json_schema())
    walk(MLPlannerOutput.model_json_schema())
    return frozenset(names)
