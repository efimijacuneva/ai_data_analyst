"""Intent routing: which workflow may handle a question.

It runs in the orchestrator, before any dataset access, on the question alone
(whether the dataset has the needed columns is the planner's decision). The router
returns a validated ``RouteDecision`` whose ``intent`` comes from a two-value
allowlist. It never names a graph node: the orchestrator maps intents to routes
through a fixed table, and anything that is not a valid decision fails closed.
"""

from functools import lru_cache
from typing import Any, Protocol

from app.agents.outputs import RouteDecision
from app.agents.prompts import ROUTER_PROMPT_VERSION, ROUTER_SYSTEM_PROMPT, router_user_message
from app.llm.base import LLMProvider, StructuredRequest
from app.llm.schema import provider_json_schema
from app.llm.structured import LLMCallRecorder, generate

ROUTER_MAX_OUTPUT_TOKENS = 512  # an enum and one sentence


class IntentRouter(Protocol):
    name: str

    def route(self, question: str) -> RouteDecision:
        """Return a decision or raise an ``LLMError``."""
        ...


class StaticIntentRouter:
    """No-LLM configuration: every question goes to the analysis path."""

    name = "static"

    def route(self, question: str) -> RouteDecision:
        return RouteDecision(intent="analysis", reason="Static routing: no classifier configured.")


@lru_cache(maxsize=1)
def route_schema() -> dict[str, Any]:
    return provider_json_schema(RouteDecision, recursion_levels=1)


class LLMIntentRouter:
    name = "llm"

    def __init__(
        self, provider: LLMProvider, *, max_output_tokens: int, recorder: LLMCallRecorder | None
    ) -> None:
        self._provider = provider
        self._max_output_tokens = min(max_output_tokens, ROUTER_MAX_OUTPUT_TOKENS)
        self._recorder = recorder

    def route(self, question: str) -> RouteDecision:
        request = StructuredRequest(
            task="route",
            system=ROUTER_SYSTEM_PROMPT,
            user=router_user_message(question),
            schema_name="route_decision",
            json_schema=route_schema(),
            max_output_tokens=self._max_output_tokens,
            prompt_version=ROUTER_PROMPT_VERSION,
        )
        return generate(self._provider, request, RouteDecision, recorder=self._recorder).value
