"""The only structures a language model may produce (all strict, all closed).

* ``RouteDecision``   - an intent from a three-value allowlist (never a node name);
* ``PlannerOutput``   - an ``AnalysisPlan`` (the Phase 4 DSL, no second format) or a
                        reasoned refusal;
* ``MLPlannerOutput`` - an ``MLPlan`` (allowlisted task, columns, model-family enums;
                        Phase 7) or a reasoned refusal;
* ``NarrativeOutput`` - short report prose, grounding-checked before use.

None of them has a field for SQL, code, a user/dataset id, a storage key, a path or
a credential. ``extra="forbid"`` rejects anything the model adds.
"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.services.analysis.plan import AnalysisPlan
from app.services.ml.plan import MLPlan

MAX_REASON_LENGTH = 300
MAX_SUMMARY_LENGTH = 1200
MAX_POINT_LENGTH = 300
MAX_KEY_POINTS = 5
MAX_CAVEATS = 3

Reason = Annotated[str, StringConstraints(max_length=MAX_REASON_LENGTH)]
Sentence = Annotated[str, StringConstraints(min_length=1, max_length=MAX_POINT_LENGTH)]


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class RouteDecision(_Output):
    """The graph, not the model, maps an intent to a route (see nodes.ROUTES)."""

    intent: Literal["analysis", "ml", "unsupported"]
    reason: Reason


class PlannerOutput(_Output):
    decision: Literal["plan", "cannot_plan"]
    plan: AnalysisPlan | None
    reason: Reason | None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.decision == "plan" and self.plan is None:
            raise ValueError("decision 'plan' requires a plan")
        if self.decision == "cannot_plan" and self.plan is not None:
            raise ValueError("decision 'cannot_plan' must not include a plan")
        return self


class MLPlannerOutput(_Output):
    decision: Literal["plan", "cannot_plan"]
    plan: MLPlan | None
    reason: Reason | None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.decision == "plan" and self.plan is None:
            raise ValueError("decision 'plan' requires a plan")
        if self.decision == "cannot_plan" and self.plan is not None:
            raise ValueError("decision 'cannot_plan' must not include a plan")
        return self


class NarrativeOutput(_Output):
    summary: Annotated[str, StringConstraints(min_length=1, max_length=MAX_SUMMARY_LENGTH)]
    key_points: list[Sentence] = Field(max_length=MAX_KEY_POINTS)
    caveats: list[Sentence] = Field(max_length=MAX_CAVEATS)

    def texts(self) -> list[str]:
        return [self.summary, *self.key_points, *self.caveats]
