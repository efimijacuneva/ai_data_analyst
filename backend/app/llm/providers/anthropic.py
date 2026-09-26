"""Anthropic Messages API provider (official ``anthropic`` SDK).

* Structured output via ``output_config.format`` (JSON schema derived in schema.py);
  the answer is still validated by the strict Pydantic model afterwards.
* The stable system prompt is marked for prompt caching.
* Timeouts and retries are the SDK's: bounded ``max_retries`` with exponential
  backoff, applied only to connection errors, 408/409/429 and 5xx.
* SDK exceptions are converted to safe ``LLMProviderError`` classes (``from None``:
  no SDK message, request or header survives into logs or responses).
* No sampling parameters: current Claude models reject them (use ``effort``).
"""

from typing import Literal

import anthropic
from anthropic.types import MessageParam, OutputConfigParam, TextBlockParam

from app.llm.base import LLMResponse, LLMUsage, StopReason, StructuredRequest
from app.llm.errors import (
    LLMAuthenticationError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
)

_STOP_REASONS: dict[str, StopReason] = {
    "end_turn": "complete",
    "stop_sequence": "complete",
    "max_tokens": "max_tokens",
    "refusal": "refused",
}

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class AnthropicProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float,
        max_retries: int,
        base_url: str | None = None,
        effort: Effort | None = None,
        http_client: anthropic.DefaultHttpxClient | None = None,
    ) -> None:
        self._model = model
        self._effort = effort
        self._client = anthropic.Anthropic(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )

    @property
    def name(self) -> str:
        return "anthropic"

    @property
    def model(self) -> str:
        return self._model

    def complete(self, request: StructuredRequest) -> LLMResponse:
        output_config: OutputConfigParam = {
            "format": {"type": "json_schema", "schema": request.json_schema}
        }
        if self._effort is not None:
            output_config["effort"] = self._effort
        system: list[TextBlockParam] = [
            {"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}
        ]
        messages: list[MessageParam] = [{"role": "user", "content": request.user}]
        try:
            message = self._client.messages.create(
                model=self._model,
                max_tokens=request.max_output_tokens,
                system=system,
                messages=messages,
                output_config=output_config,
            )
        except anthropic.APIError as exc:
            raise _map_error(exc) from None
        text = "".join(block.text for block in message.content if block.type == "text")
        return LLMResponse(
            text=text,
            stop_reason=_STOP_REASONS.get(str(message.stop_reason), "other"),
            usage=LLMUsage(
                input_tokens=message.usage.input_tokens, output_tokens=message.usage.output_tokens
            ),
        )


def _map_error(exc: anthropic.APIError) -> LLMProviderError:
    # Most specific first: APITimeoutError is a subclass of APIConnectionError.
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMTimeoutError()
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMUnavailableError()
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return LLMAuthenticationError()
    if isinstance(exc, anthropic.RateLimitError):
        return LLMRateLimitError()
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return LLMUnavailableError()  # includes 529 overloaded
    return LLMRequestError()
