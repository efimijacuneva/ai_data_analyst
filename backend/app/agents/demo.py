"""Offline "model" for the fake provider: key-less local runs and the demo smoke test.

It plays the LLM roles deterministically, reading only the delimited data blocks of
the request (exactly what a real model receives):

* route   - "analysis" / "ml" for the registered example questions, else "unsupported";
* plan    - the registered AnalysisPlan template for the question (``DEMO_CATALOG``);
* ml_plan - the registered MLPlan for the question (``DEMO_ML_CATALOG``, Phase 7);
* report  - the fact-only narrative of the facts it was given.

It is not language understanding, and it makes no network calls. Everything it
returns goes through the same parsing, validation and grounding as a real model's
answer.
"""

from typing import Any

from pydantic import BaseModel

from app.agents.narrative import fact_only_output
from app.agents.outputs import MLPlannerOutput, PlannerOutput, RouteDecision
from app.agents.planner import DEMO_CATALOG, normalize_question
from app.llm.base import StructuredRequest
from app.llm.prompting import extract_block

UNKNOWN_QUESTION = "The offline demo model only knows the registered example questions."

# Registered ML questions for the churn sample dataset (sample_data/churn.csv).
_CHURN_INPUTS = [
    "tenure_months",
    "plan",
    "contract",
    "payment_method",
    "support_tickets",
    "has_streaming",
]
DEMO_ML_CATALOG: dict[str, dict[str, Any]] = {
    "predict churn": {
        "task_type": "classification",
        "target_column": "churned",
        "feature_columns": [*_CHURN_INPUTS, "monthly_charges"],
    },
    "predict monthly charges": {
        "task_type": "regression",
        "target_column": "monthly_charges",
        "feature_columns": _CHURN_INPUTS,
    },
}

_PLANS = {normalize_question(question): plan for question, plan in DEMO_CATALOG.items()}
_ML_PLANS = {normalize_question(question): plan for question, plan in DEMO_ML_CATALOG.items()}


def demo_responder(request: StructuredRequest) -> BaseModel | dict[str, Any]:
    if request.task == "report":
        return fact_only_output(extract_block(request.user, "analysis_facts"))
    question = normalize_question(extract_block(request.user, "user_question")["question"])
    template: dict[str, Any] | None = _PLANS.get(question)
    ml_template: dict[str, Any] | None = _ML_PLANS.get(question)
    if request.task == "route":
        if template:
            return RouteDecision(intent="analysis", reason="Registered example question.")
        if ml_template:
            return RouteDecision(intent="ml", reason="Registered example ML question.")
        return RouteDecision(intent="unsupported", reason=UNKNOWN_QUESTION)
    if request.task == "ml_plan":
        if ml_template is None:
            return {"decision": "cannot_plan", "plan": None, "reason": UNKNOWN_QUESTION}
        return MLPlannerOutput.model_validate(
            {"decision": "plan", "plan": ml_template, "reason": None}
        )
    if template is None:
        return {"decision": "cannot_plan", "plan": None, "reason": UNKNOWN_QUESTION}
    return PlannerOutput.model_validate({"decision": "plan", "plan": template, "reason": None})
