"""The planner boundary: question + dataset context -> AnalysisPlan (never SQL).

``Planner`` is the seam Phase 6 replaces with an LLM-backed implementation. The rest
of the graph only sees the protocol, so it does not know (or care) whether a plan
came from a lookup table or a model.

``DeterministicPlanner`` is the Phase 5 stand-in. It does **not** understand natural
language: it maps a small set of registered questions (after trivial normalisation)
to fixed plan templates, and rejects everything else. It exists to exercise the
graph, the validation boundaries and the engine integration without an API key.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.agents.models import DatasetContext, PlanIssueModel
from app.services.analysis.plan import AnalysisPlan


class PlanningError(Exception):
    """The planner could not produce a plan (e.g. provider failure in Phase 6)."""

    code = "PLANNING_FAILED"
    message = "No analysis plan could be produced for this question."


class UnsupportedRequestError(PlanningError):
    code = "UNSUPPORTED_REQUEST"
    message = "This question is not supported by the current planner."


@dataclass(frozen=True)
class PlanningRequest:
    question: str
    context: DatasetContext
    attempt: int = 1
    # Issues found in the previous attempt's plan. An LLM planner (Phase 6) uses them to
    # repair its plan; the deterministic planner has nothing to repair and ignores them.
    feedback: tuple[PlanIssueModel, ...] = field(default_factory=tuple)


class Planner(Protocol):
    name: str

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        """Return a plan, or raise PlanningError / pydantic.ValidationError."""
        ...


def normalize_question(question: str) -> str:
    """Case, whitespace and trailing punctuation only: this is not language understanding."""
    return re.sub(r"\s+", " ", question).strip().rstrip("?.!").strip().lower()


class DeterministicPlanner:
    """Exact-match catalog of question -> plan template (JSON-like, as an LLM would emit)."""

    name = "deterministic"

    def __init__(self, catalog: Mapping[str, Mapping[str, Any]]) -> None:
        self._catalog = {normalize_question(q): dict(plan) for q, plan in catalog.items()}

    @property
    def questions(self) -> list[str]:
        return sorted(self._catalog)

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        template = self._catalog.get(normalize_question(request.question))
        if template is None:
            raise UnsupportedRequestError(
                "The Phase 5 deterministic planner only answers registered example "
                "questions; natural-language planning arrives in Phase 6."
            )
        # Same structural validation an LLM's JSON output will get.
        return AnalysisPlan.model_validate(template)


# Registered demo questions for the Phase 3 sample datasets (used by the smoke test and
# the default API wiring until Phase 6). Plans are plain JSON-like data on purpose.
DEMO_CATALOG: dict[str, dict[str, Any]] = {
    "total revenue by category": {
        "group_by": [{"column": "product_category"}],
        "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
        "order_by": [{"field": "revenue", "direction": "desc"}],
    },
    "monthly revenue trend": {
        "group_by": [{"column": "order_date", "granularity": "month", "alias": "month"}],
        "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
    },
    "top customers": {
        "group_by": [{"column": "customer_id"}],
        "aggregations": [
            {"function": "sum", "column": "revenue", "alias": "revenue"},
            {"function": "count", "alias": "orders"},
        ],
        "order_by": [{"field": "revenue", "direction": "desc"}],
        "limit": 10,
    },
    "average order value": {
        "aggregations": [
            {"function": "avg", "column": "revenue", "alias": "average_order_value"},
            {"function": "count", "alias": "orders"},
        ],
    },
    "customers by region": {
        "group_by": [{"column": "region"}],
        "aggregations": [{"function": "count", "alias": "customers"}],
        "order_by": [{"field": "customers", "direction": "desc"}],
    },
    "churned customers by contract": {
        "filters": [{"column": "churned", "op": "eq", "value": "Yes"}],
        "group_by": [{"column": "contract"}],
        "aggregations": [{"function": "count", "alias": "churned_customers"}],
        "order_by": [{"field": "churned_customers", "direction": "desc"}],
    },
    "average monthly charges by plan": {
        "group_by": [{"column": "plan"}],
        "aggregations": [
            {"function": "avg", "column": "monthly_charges", "alias": "avg_monthly_charges"}
        ],
    },
    "tenure vs monthly charges": {
        "select": ["tenure_months", "monthly_charges"],
        "limit": 500,
    },
}


def demo_planner() -> DeterministicPlanner:
    return DeterministicPlanner(DEMO_CATALOG)
