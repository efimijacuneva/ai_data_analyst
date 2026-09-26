"""The ML planner boundary: request + dataset context -> MLPlan (never code).

Mirrors ``planner.py``: the graph sees only the ``MLPlanner`` protocol; ``LLMMLPlanner``
asks the configured ``LLMProvider`` for an ``MLPlannerOutput`` (an allowlisted MLPlan
or a reasoned refusal), parsed strictly. The model picks a task type, a target and
feature *column names* and, optionally, model-family *enum values*; it cannot name a
class, an import, a hyperparameter, a path or any code.
"""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Protocol

from app.agents.models import DatasetContext, PlanIssueModel
from app.agents.outputs import MLPlannerOutput
from app.agents.planner import UnsupportedRequestError
from app.agents.prompts import (
    ML_PLANNER_PROMPT_VERSION,
    ml_planner_system_prompt,
    ml_planner_user_message,
)
from app.llm.base import LLMProvider, StructuredRequest
from app.llm.schema import provider_json_schema
from app.llm.structured import LLMCallRecorder, generate
from app.services.ml.plan import MLPlan
from app.services.ml.validation import MLLimits


@dataclass(frozen=True)
class MLPlanningRequest:
    question: str
    context: DatasetContext
    attempt: int = 1
    feedback: tuple[PlanIssueModel, ...] = field(default_factory=tuple)
    previous_plan: MLPlan | None = None


class MLPlanner(Protocol):
    name: str

    def create_plan(self, request: MLPlanningRequest) -> MLPlan:
        """Return a plan, or raise PlanningError / pydantic.ValidationError / LLMError."""
        ...


@lru_cache(maxsize=1)
def ml_planner_schema() -> dict[str, Any]:
    return provider_json_schema(MLPlannerOutput, recursion_levels=1)


class LLMMLPlanner:
    name = "llm"

    def __init__(
        self,
        provider: LLMProvider,
        *,
        limits: MLLimits,
        max_output_tokens: int,
        recorder: LLMCallRecorder | None,
    ) -> None:
        self._provider = provider
        self._limits = limits
        self._max_output_tokens = max_output_tokens
        self._recorder = recorder

    def create_plan(self, request: MLPlanningRequest) -> MLPlan:
        structured = StructuredRequest(
            task="ml_plan",
            system=ml_planner_system_prompt(self._limits),
            user=ml_planner_user_message(
                request.question,
                request.context,
                previous_plan=request.previous_plan,
                issues=request.feedback,
            ),
            schema_name="ml_plan",
            json_schema=ml_planner_schema(),
            max_output_tokens=self._max_output_tokens,
            prompt_version=ML_PLANNER_PROMPT_VERSION,
        )
        output = generate(
            self._provider,
            structured,
            MLPlannerOutput,
            attempt=request.attempt,
            recorder=self._recorder,
        ).value
        if output.plan is None:  # decision "cannot_plan"
            raise UnsupportedRequestError(reason=output.reason)
        return output.plan
