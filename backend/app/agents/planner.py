"""The planner boundary: question + dataset context -> AnalysisPlan (never SQL).

The rest of the graph only sees the ``Planner`` protocol, so it does not know (or
care) whether a plan came from a model or a lookup table.

* ``LLMPlanner`` (default): asks the configured ``LLMProvider`` for a
  ``PlannerOutput`` (an AnalysisPlan or a reasoned refusal), parsed strictly. It never
  sees a query and has no way to express one.
* ``DeterministicPlanner``: maps registered example questions to fixed plan templates,
  for runs with no LLM at all (``AGENT_PLANNER=deterministic``).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Protocol

from app.agents.models import DatasetContext, PlanIssueModel
from app.agents.outputs import PlannerOutput
from app.agents.prompts import (
    PLANNER_PROMPT_VERSION,
    planner_system_prompt,
    planner_user_message,
)
from app.llm.base import LLMProvider, StructuredRequest
from app.llm.schema import provider_json_schema
from app.llm.structured import LLMCallRecorder, generate
from app.services.analysis.plan import MAX_EXPRESSION_DEPTH, AnalysisPlan


class PlanningError(Exception):
    """The planner could not produce a plan for this question."""

    code = "PLANNING_FAILED"
    message = "No analysis plan could be produced for this question."


class UnsupportedRequestError(PlanningError):
    code = "UNSUPPORTED_REQUEST"
    message = "This question cannot be answered with the available analyses."

    def __init__(self, message: str | None = None, *, reason: str | None = None) -> None:
        super().__init__(message or self.message)
        # Model-written explanation (bounded; shown to the requesting user as an issue,
        # never used as an error message or logged).
        self.reason = reason


@dataclass(frozen=True)
class PlanningRequest:
    question: str
    context: DatasetContext
    attempt: int = 1
    # Repair input: the previous attempt's plan (None if it could not be parsed) and the
    # issues found in it. The LLM planner sends both back to the model; the
    # deterministic planner has nothing to repair and ignores them.
    feedback: tuple[PlanIssueModel, ...] = field(default_factory=tuple)
    previous_plan: AnalysisPlan | None = None


class Planner(Protocol):
    name: str

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        """Return a plan, or raise PlanningError / pydantic.ValidationError / LLMError."""
        ...


@lru_cache(maxsize=1)
def planner_schema() -> dict[str, Any]:
    """Constrained-decoding schema for PlannerOutput, derived from AnalysisPlan itself."""
    # Expression depth d allows d-1 nested binary levels (the leaves are operands).
    return provider_json_schema(PlannerOutput, recursion_levels=MAX_EXPRESSION_DEPTH - 1)


class LLMPlanner:
    """One provider call per attempt; the graph owns the (bounded) attempt loop."""

    name = "llm"

    def __init__(
        self, provider: LLMProvider, *, max_output_tokens: int, recorder: LLMCallRecorder | None
    ) -> None:
        self._provider = provider
        self._max_output_tokens = max_output_tokens
        self._recorder = recorder

    def create_plan(self, request: PlanningRequest) -> AnalysisPlan:
        structured = StructuredRequest(
            task="plan",
            system=planner_system_prompt(),
            user=planner_user_message(
                request.question,
                request.context,
                previous_plan=request.previous_plan,
                issues=request.feedback,
            ),
            schema_name="analysis_plan",
            json_schema=planner_schema(),
            max_output_tokens=self._max_output_tokens,
            prompt_version=PLANNER_PROMPT_VERSION,
        )
        output = generate(
            self._provider,
            structured,
            PlannerOutput,
            attempt=request.attempt,
            recorder=self._recorder,
        ).value
        if output.plan is None:  # decision "cannot_plan" (the model validator ensures it)
            raise UnsupportedRequestError(reason=output.reason)
        return output.plan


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
                "The deterministic planner only answers registered example questions; "
                "natural-language planning needs AGENT_PLANNER=llm."
            )
        # Same structural validation an LLM's JSON output will get.
        return AnalysisPlan.model_validate(template)


# Registered demo questions for the sample datasets: the deterministic planner's
# catalog and the offline demo responder of the fake LLM provider (demo.py).
def _year(column: str, year: int) -> dict[str, Any]:
    """A filter for one calendar year of a date column."""
    return {"column": column, "op": "between", "low": f"{year}-01-01", "high": f"{year}-12-31"}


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
    # Shares, growth and correlation: computed by the engine's measures, never by a model.
    "share of revenue by category": {
        "group_by": [{"column": "product_category"}],
        "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
        "measures": [{"kind": "share_of_total", "alias": "revenue_share", "of": "revenue"}],
        "order_by": [{"field": "revenue_share", "direction": "desc"}],
    },
    "percentage of revenue from electronics": {
        "aggregations": [
            {
                "function": "sum",
                "column": "revenue",
                "alias": "electronics_revenue",
                "filters": [{"column": "product_category", "op": "eq", "value": "Electronics"}],
            },
            {"function": "sum", "column": "revenue", "alias": "total_revenue"},
        ],
        "measures": [
            {
                "kind": "ratio",
                "alias": "electronics_share",
                "numerator": "electronics_revenue",
                "denominator": "total_revenue",
                "percent": True,
            }
        ],
    },
    "revenue growth from 2024 to 2025": {
        "aggregations": [
            {
                "function": "sum",
                "column": "revenue",
                "alias": "revenue_2024",
                "filters": [_year("order_date", 2024)],
            },
            {
                "function": "sum",
                "column": "revenue",
                "alias": "revenue_2025",
                "filters": [_year("order_date", 2025)],
            },
        ],
        "measures": [
            {
                "kind": "difference",
                "alias": "revenue_change",
                "value": "revenue_2025",
                "baseline": "revenue_2024",
            },
            {
                "kind": "percent_change",
                "alias": "revenue_growth",
                "value": "revenue_2025",
                "baseline": "revenue_2024",
            },
        ],
    },
    "correlation between tenure and monthly charges": {
        "aggregations": [
            {
                "function": "correlation",
                "column": "monthly_charges",
                "other_column": "tenure_months",
                "alias": "tenure_charges_correlation",
            }
        ],
    },
}


def demo_planner() -> DeterministicPlanner:
    return DeterministicPlanner(DEMO_CATALOG)
