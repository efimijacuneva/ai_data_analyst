"""A provider wrapper that charges every call to one user before making it.

The counting and the daily limit live in ``app.services.llm_usage``; see there for the
rules. The fake provider is never wrapped: it costs nothing.
"""

import uuid

from app.llm.base import LLMProvider, LLMResponse, StructuredRequest
from app.services.llm_usage import LLMUsageLimiter


class UsageLimitedProvider:
    """An LLMProvider that charges each call to one user before making it."""

    def __init__(self, inner: LLMProvider, limiter: LLMUsageLimiter, user_id: uuid.UUID) -> None:
        self._inner = inner
        self._limiter = limiter
        self._user_id = user_id

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def model(self) -> str:
        return self._inner.model

    def complete(self, request: StructuredRequest) -> LLMResponse:
        self._limiter.consume(self._user_id)  # before the call: a refused call costs nothing
        return self._inner.complete(request)


def limit_usage(
    provider: LLMProvider, limiter: LLMUsageLimiter | None, user_id: uuid.UUID
) -> LLMProvider:
    """``provider`` charged to ``user_id``; unchanged for the fake provider or no limit."""
    if limiter is None or not limiter.enabled or provider.name == "fake":
        return provider
    return UsageLimitedProvider(provider, limiter, user_id)
