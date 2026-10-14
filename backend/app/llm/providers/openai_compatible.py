"""OpenAI-compatible Chat Completions provider (``openai`` SDK, configurable base URL).

Works with any service exposing ``/chat/completions`` (OpenAI itself, vLLM, Ollama,
LiteLLM, OpenRouter, ...). Nothing here assumes the service *is* OpenAI:

* ``response_format`` is ``json_schema`` (non-strict) by default, or ``json_object``
  (plain JSON mode) for services without schema support, where the schema is appended to
  the system message instead; either way the model sees the schema once, and the answer
  is validated by the strict Pydantic model afterwards;
* ``max_tokens`` (not ``max_completion_tokens``) for the widest compatibility;
* timeouts/retries/error mapping as in the Anthropic provider; an answer the service itself
  rejected as invalid JSON (Groq: ``json_validate_failed``) is a malformed answer, repairable
  like one received here, not a failed request.
"""

import json
import logging
import re
from typing import Literal

import openai
from openai.types.chat import ChatCompletionMessageParam, completion_create_params

from app.llm.base import LLMResponse, LLMUsage, StopReason, StructuredRequest
from app.llm.errors import (
    LLMAuthenticationError,
    LLMError,
    LLMMalformedOutputError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
)

logger = logging.getLogger(__name__)

_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "complete",
    "length": "max_tokens",
    "content_filter": "refused",
}
# Error codes of services that validate the model's JSON themselves and reject the answer
# instead of returning it. The error body may carry the rejected answer: it is never read.
_INVALID_ANSWER_CODES = frozenset({"json_validate_failed"})
_PROVIDER_CODE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")


class OpenAICompatibleProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        response_format: Literal["json_schema", "json_object"] = "json_schema",
        temperature: float | None = None,
        http_client: openai.DefaultHttpxClient | None = None,
    ) -> None:
        self._model = model
        self._response_format = response_format
        self._temperature = temperature
        self._client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )

    @property
    def name(self) -> str:
        return "openai_compatible"

    @property
    def model(self) -> str:
        return self._model

    def complete(self, request: StructuredRequest) -> LLMResponse:
        response_format: completion_create_params.ResponseFormat = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema_name,
                    "schema": request.json_schema,
                    "strict": False,
                },
            }
            if self._response_format == "json_schema"
            else {"type": "json_object"}
        )
        system = request.system
        if self._response_format == "json_object":
            # Plain JSON mode carries no schema, and prompts do not repeat it (it travels with
            # the request): the model reads it once, here.
            schema = json.dumps(request.json_schema, separators=(",", ":"))
            system = f"{system}\n\nJSON schema of the answer:\n{schema}"
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system},
            {"role": "user", "content": request.user},
        ]
        try:
            completion = self._client.chat.completions.create(
                model=self._model,
                max_tokens=request.max_output_tokens,
                messages=messages,
                response_format=response_format,
                # Omitted (not null) when unset: many services reject an explicit null.
                temperature=openai.omit if self._temperature is None else self._temperature,
            )
        except openai.APIError as exc:
            raise _map_error(exc) from None
        if not completion.choices:
            return LLMResponse(text="", stop_reason="other")
        choice = completion.choices[0]
        refused = bool(getattr(choice.message, "refusal", None))
        stop: StopReason = (
            "refused" if refused else _FINISH_REASONS.get(str(choice.finish_reason), "other")
        )
        usage = completion.usage
        return LLMResponse(
            text=choice.message.content or "",
            stop_reason=stop,
            usage=LLMUsage(
                input_tokens=usage.prompt_tokens if usage else None,
                output_tokens=usage.completion_tokens if usage else None,
            ),
        )


def _map_error(exc: openai.APIError) -> LLMError:
    if isinstance(exc, openai.APITimeoutError):
        return LLMTimeoutError()
    if isinstance(exc, openai.APIConnectionError):
        return LLMUnavailableError()
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        return LLMAuthenticationError()
    if isinstance(exc, openai.RateLimitError):
        return LLMRateLimitError()
    if not isinstance(exc, openai.APIStatusError):
        return LLMRequestError()
    code = _provider_code(exc)
    if code in _INVALID_ANSWER_CODES:
        return LLMMalformedOutputError(
            issues=[
                {"path": "", "code": "malformed_json", "message": "The answer was not valid JSON."}
            ]
        )
    if exc.status_code >= 500:
        return LLMUnavailableError()
    # Which rule the service applied (the status and its short error code, never its
    # message): enough to tell a request that is too large from a bad parameter.
    logger.warning(
        "llm_request_rejected: HTTP %s, provider code %s",
        exc.status_code,
        code,
        extra={"http_status": exc.status_code, "provider_code": code},
    )
    return LLMRequestError(details={"http_status": exc.status_code, "provider_code": code})


def _provider_code(exc: openai.APIStatusError) -> str | None:
    """The service's error code when it is an identifier (not free text), else None."""
    code = exc.code
    return code if isinstance(code, str) and _PROVIDER_CODE.fullmatch(code) else None
