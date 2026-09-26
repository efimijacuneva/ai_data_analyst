"""Offline "model" for the fake provider: key-less local runs and the demo smoke test.

It plays the three LLM roles deterministically, reading only the delimited data
blocks of the request (exactly what a real model receives):

* route  - "analysis" for the registered example questions, else "unsupported";
* plan   - the registered plan template for the question (``DEMO_CATALOG``);
* report - the fact-only narrative of the facts it was given.

It is not language understanding, and it makes no network calls. Everything it
returns goes through the same parsing, validation and grounding as a real model's
answer.
"""

from typing import Any

from pydantic import BaseModel

from app.agents.narrative import fact_only_output
from app.agents.outputs import PlannerOutput, RouteDecision
from app.agents.planner import DEMO_CATALOG, normalize_question
from app.llm.base import StructuredRequest
from app.llm.prompting import extract_block

_PLANS = {normalize_question(question): plan for question, plan in DEMO_CATALOG.items()}


def demo_responder(request: StructuredRequest) -> BaseModel | dict[str, Any]:
    if request.task == "report":
        return fact_only_output(extract_block(request.user, "analysis_facts"))
    question = normalize_question(extract_block(request.user, "user_question")["question"])
    template: dict[str, Any] | None = _PLANS.get(question)
    if request.task == "route":
        return RouteDecision(
            intent="analysis" if template else "unsupported",
            reason="Registered example question."
            if template
            else "The offline demo model only knows the registered example questions.",
        )
    if template is None:
        return {
            "decision": "cannot_plan",
            "plan": None,
            "reason": "The offline demo model only knows the registered example questions.",
        }
    return PlannerOutput.model_validate({"decision": "plan", "plan": template, "reason": None})
