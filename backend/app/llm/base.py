"""Provider-agnostic LLM interface (ADR-009).

Agents depend on ``LLMProvider`` only. A provider turns one ``StructuredRequest``
(system prompt, user message, JSON schema) into raw JSON text plus usage metadata;
parsing and validation happen once, provider-independently, in ``structured.py``.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

LLMTask = Literal["route", "plan", "ml_plan", "report"]
StopReason = Literal["complete", "max_tokens", "refused", "other"]


@dataclass(frozen=True)
class StructuredRequest:
    task: LLMTask
    system: str  # trusted, versioned instructions
    user: str  # delimited, JSON-encoded untrusted content (see prompts.py)
    schema_name: str
    json_schema: dict[str, Any]  # constrained-decoding subset (see schema.py)
    max_output_tokens: int
    prompt_version: str


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class LLMResponse:
    text: str  # the model's JSON text, unparsed
    stop_reason: StopReason
    usage: LLMUsage = field(default_factory=LLMUsage)


class LLMProvider(Protocol):
    """One structured completion per call; transient failures are retried inside."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def complete(self, request: StructuredRequest) -> LLMResponse:
        """Return the model's JSON text or raise an ``LLMProviderError`` subclass."""
        ...
