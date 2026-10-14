"""Anthropic and OpenAI-compatible providers against a mocked HTTP layer.

The real SDK clients run; only the transport is replaced (``httpx2.MockTransport``),
so request building, response parsing, SDK retries and error classes are exercised
without any network access or real key.
"""

import json
import logging
import re
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import openai
import pytest

from app.agents.outputs import RouteDecision
from app.agents.planner import DEMO_CATALOG, LLMPlanner, PlanningRequest
from app.llm.base import StructuredRequest
from app.llm.errors import (
    LLMAuthenticationError,
    LLMMalformedOutputError,
    LLMOutputTooLongError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMRequestError,
    LLMSchemaValidationError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.fake import FakeLLMProvider
from app.llm.providers.openai_compatible import OpenAICompatibleProvider
from app.llm.structured import LLMCallRecorder, generate
from tests.agent_fakes import sales_context

FAKE_KEY = "sk-test-not-a-real-key-0123456789"
ROUTE_JSON = '{"intent": "analysis", "reason": "A grouped total."}'
REQUEST = StructuredRequest(
    task="route",
    system="SYSTEM PROMPT",
    user="<user_question>\n{}\n</user_question>",
    schema_name="route_decision",
    json_schema={"type": "object", "properties": {}, "additionalProperties": False},
    max_output_tokens=300,
    prompt_version="router-v1",
)

Handler = Callable[[httpx2.Request], httpx2.Response]


class Recorder:
    """Mock transport handler that records requests and replies from a list."""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self.responses[min(len(self.requests), len(self.responses)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def body(self, index: int = 0) -> dict[str, Any]:
        return json.loads(self.requests[index].content)  # type: ignore[no-any-return]


def anthropic_message(
    text: str = ROUTE_JSON, stop_reason: str = "end_turn", usage: dict[str, int] | None = None
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 120, "output_tokens": 15},
        },
    )


def openai_completion(
    content: str | None = ROUTE_JSON,
    finish_reason: str = "stop",
    refusal: str | None = None,
    usage: dict[str, int] | None = None,
    choices: bool = True,
    with_usage: bool = True,
) -> httpx2.Response:
    body: dict[str, Any] = {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ]
        if choices
        else [],
    }
    if with_usage:
        body["usage"] = usage or {"prompt_tokens": 90, "completion_tokens": 12, "total_tokens": 102}
    return httpx2.Response(200, json=body)


def error(
    status: int, kind: str = "error", headers: dict[str, str] | None = None
) -> httpx2.Response:
    return httpx2.Response(
        status,
        json={"type": "error", "error": {"type": kind, "message": f"upstream says {FAKE_KEY}"}},
        headers=headers,
    )


def make_anthropic(handler: Handler, max_retries: int = 0, **kwargs: Any) -> AnthropicProvider:
    return AnthropicProvider(
        api_key=FAKE_KEY,
        model="claude-test",
        timeout_seconds=5,
        max_retries=max_retries,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
        **kwargs,
    )


def make_openai(handler: Handler, max_retries: int = 0, **kwargs: Any) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        api_key=FAKE_KEY,
        model="gpt-test",
        base_url=kwargs.pop("base_url", "https://llm.internal.example/v1"),
        timeout_seconds=5,
        max_retries=max_retries,
        http_client=openai.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
        **kwargs,
    )


# --- Anthropic ----------------------------------------------------------------------------------


def test_anthropic_success_request_shape_and_usage() -> None:
    transport = Recorder(anthropic_message())
    provider = make_anthropic(transport)

    response = provider.complete(REQUEST)

    assert (provider.name, provider.model) == ("anthropic", "claude-test")
    assert response.text == ROUTE_JSON
    assert response.stop_reason == "complete"
    assert (response.usage.input_tokens, response.usage.output_tokens) == (120, 15)
    assert response.usage.total_tokens == 135
    [request] = transport.requests
    assert request.url.path == "/v1/messages"
    assert request.headers["x-api-key"] == FAKE_KEY  # sent to the provider, nowhere else
    body = transport.body()
    assert body["model"] == "claude-test"
    assert body["max_tokens"] == 300
    assert body["system"] == [
        {"type": "text", "text": "SYSTEM PROMPT", "cache_control": {"type": "ephemeral"}}
    ]
    assert body["messages"] == [{"role": "user", "content": REQUEST.user}]
    assert body["output_config"] == {
        "format": {"type": "json_schema", "schema": REQUEST.json_schema}
    }
    # No tool calling and no sampling parameters.
    assert not {"tools", "tool_choice", "temperature", "top_p", "top_k"} & set(body)


def test_anthropic_effort_and_base_url() -> None:
    transport = Recorder(anthropic_message())
    provider = make_anthropic(transport, effort="low", base_url="https://gateway.example/anthropic")

    provider.complete(REQUEST)

    assert str(transport.requests[0].url) == "https://gateway.example/anthropic/v1/messages"
    assert transport.body()["output_config"]["effort"] == "low"


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("max_tokens", "max_tokens"), ("refusal", "refused"), ("pause_turn", "other")],
)
def test_anthropic_stop_reasons(stop_reason: str, expected: str) -> None:
    provider = make_anthropic(Recorder(anthropic_message(stop_reason=stop_reason)))

    assert provider.complete(REQUEST).stop_reason == expected


def _timeout(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout("timed out", request=request)


def _refused(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_timeout, LLMTimeoutError),
        (_refused, LLMUnavailableError),
        (Recorder(error(401, "authentication_error")), LLMAuthenticationError),
        (Recorder(error(403, "permission_error")), LLMAuthenticationError),
        (Recorder(error(429, "rate_limit_error")), LLMRateLimitError),
        (Recorder(error(500, "api_error")), LLMUnavailableError),
        (Recorder(error(529, "overloaded_error")), LLMUnavailableError),
        (Recorder(error(400, "invalid_request_error")), LLMRequestError),
        (Recorder(error(404, "not_found_error")), LLMRequestError),
    ],
)
def test_anthropic_errors_are_mapped_to_safe_errors(
    reply: Handler, expected: type[LLMProviderError], caplog: pytest.LogCaptureFixture
) -> None:
    provider = make_anthropic(reply)

    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as info:
        provider.complete(REQUEST)

    _assert_safe(info.value, caplog)


def _assert_safe(exc: Exception, caplog: pytest.LogCaptureFixture) -> None:
    # Fixed message, no SDK exception chained, no key anywhere.
    assert exc.__cause__ is None
    assert exc.__suppress_context__
    for text in (str(exc), repr(exc), caplog.text):
        assert FAKE_KEY not in text
        assert "upstream says" not in text


def test_anthropic_retries_only_transient_errors_and_is_bounded() -> None:
    fast = {"retry-after-ms": "1"}
    transient = Recorder(error(503, "api_error", fast))
    permanent = Recorder(error(401, "authentication_error", fast))

    with pytest.raises(LLMUnavailableError):
        make_anthropic(transient, max_retries=2).complete(REQUEST)
    with pytest.raises(LLMAuthenticationError):
        make_anthropic(permanent, max_retries=2).complete(REQUEST)

    assert len(transient.requests) == 3  # 1 + LLM_MAX_RETRIES
    assert len(permanent.requests) == 1  # authentication failures are never retried


def test_anthropic_malformed_answer_is_an_output_error_with_usage_recorded() -> None:
    provider = make_anthropic(Recorder(anthropic_message(text="Sure! {intent: analysis")))
    recorder = LLMCallRecorder()

    with pytest.raises(LLMMalformedOutputError):
        generate(provider, REQUEST, RouteDecision, recorder=recorder)

    [record] = recorder.drain()
    assert (record.status, record.error_code) == ("error", "LLM_MALFORMED_OUTPUT")
    assert (record.usage.input, record.usage.output, record.usage.total) == (120, 15, 135)
    assert (record.provider, record.model) == ("anthropic", "claude-test")


# --- OpenAI-compatible -------------------------------------------------------------------------


def test_openai_success_request_shape_base_url_and_usage() -> None:
    transport = Recorder(openai_completion())
    provider = make_openai(transport, base_url="http://localhost:11434/v1")

    response = provider.complete(REQUEST)

    assert (provider.name, provider.model) == ("openai_compatible", "gpt-test")
    assert (response.text, response.stop_reason) == (ROUTE_JSON, "complete")
    assert (response.usage.input_tokens, response.usage.output_tokens) == (90, 12)
    [request] = transport.requests
    assert str(request.url) == "http://localhost:11434/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    body = transport.body()
    assert body["model"] == "gpt-test"
    assert body["max_tokens"] == 300
    assert body["messages"] == [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": REQUEST.user},
    ]
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "route_decision", "schema": REQUEST.json_schema, "strict": False},
    }
    assert not {"tools", "tool_choice", "functions", "temperature"} & set(body)


def test_openai_json_object_mode_and_temperature() -> None:
    transport = Recorder(openai_completion())

    make_openai(transport, response_format="json_object", temperature=0.2).complete(REQUEST)

    body = transport.body()
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.2


def _schema_copies(request: httpx2.Request) -> int:
    """How many copies of a JSON schema an HTTP request carries: each has one "$defs" key
    (its references, "#/$defs/...", are not counted)."""
    return len(re.findall(r"\$defs(?!/)", request.content.decode()))


def _planning_request() -> StructuredRequest:
    """The analysis planner's real request (its prompt and schema), for the sales sample."""
    plan = {"decision": "plan", "plan": DEMO_CATALOG["total revenue by category"], "reason": None}
    fake = FakeLLMProvider(script={"plan": [plan]})
    question = "total revenue by category"
    LLMPlanner(fake, max_output_tokens=4096, recorder=None).create_plan(
        PlanningRequest(question=question, context=sales_context())
    )
    [request] = fake.requests
    return request


@pytest.mark.parametrize("response_format", ["json_schema", "json_object"])
def test_openai_a_planning_request_carries_its_schema_exactly_once(response_format: str) -> None:
    """It used to carry it twice (in the planner prompt and as the answer format)."""
    request = _planning_request()
    transport = Recorder(openai_completion())

    make_openai(transport, response_format=response_format).complete(request)

    assert _schema_copies(transport.requests[0]) == 1
    body = transport.body()
    system = body["messages"][0]["content"]
    if response_format == "json_schema":
        assert body["response_format"]["json_schema"]["schema"] == request.json_schema
        assert system == request.system
    else:  # plain JSON mode carries no schema: the provider adds it to the system message
        assert body["response_format"] == {"type": "json_object"}
        prompt, schema = system.split("\n\nJSON schema of the answer:\n")
        assert (prompt, json.loads(schema)) == (request.system, request.json_schema)


def test_anthropic_a_planning_request_carries_its_schema_exactly_once() -> None:
    request = _planning_request()
    transport = Recorder(anthropic_message())

    make_anthropic(transport).complete(request)

    assert _schema_copies(transport.requests[0]) == 1
    assert transport.body()["output_config"]["format"]["schema"] == request.json_schema


@pytest.mark.parametrize(
    ("response", "stop_reason", "text"),
    [
        (openai_completion(finish_reason="length"), "max_tokens", ROUTE_JSON),
        (openai_completion(finish_reason="content_filter"), "refused", ROUTE_JSON),
        (openai_completion(content=None, refusal="I can't help with that."), "refused", ""),
        (openai_completion(finish_reason="tool_calls"), "other", ROUTE_JSON),
        (openai_completion(choices=False), "other", ""),
    ],
)
def test_openai_finish_reasons(response: httpx2.Response, stop_reason: str, text: str) -> None:
    result = make_openai(Recorder(response)).complete(REQUEST)

    assert (result.stop_reason, result.text) == (stop_reason, text)


def test_openai_missing_usage_is_none() -> None:
    response = make_openai(Recorder(openai_completion(with_usage=False))).complete(REQUEST)

    assert (response.usage.input_tokens, response.usage.total_tokens) == (None, None)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_timeout, LLMTimeoutError),
        (_refused, LLMUnavailableError),
        (Recorder(error(401)), LLMAuthenticationError),
        (Recorder(error(403)), LLMAuthenticationError),
        (Recorder(error(429)), LLMRateLimitError),
        (Recorder(error(502)), LLMUnavailableError),
        (Recorder(error(400)), LLMRequestError),
        (Recorder(error(422)), LLMRequestError),
    ],
)
def test_openai_errors_are_mapped_to_safe_errors(
    reply: Handler, expected: type[LLMProviderError], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as info:
        make_openai(reply).complete(REQUEST)

    _assert_safe(info.value, caplog)


def test_openai_retries_are_bounded() -> None:
    transient = Recorder(error(429, headers={"retry-after-ms": "1"}))

    with pytest.raises(LLMRateLimitError):
        make_openai(transient, max_retries=1).complete(REQUEST)

    assert len(transient.requests) == 2


def service_error(status: int, code: str | None, generation: str | None = None) -> httpx2.Response:
    """An error body as Groq sends it (``failed_generation``: the answer it rejected)."""
    body: dict[str, Any] = {
        "message": f"upstream says {FAKE_KEY}",
        "type": "invalid_request_error",
        "code": code,
    }
    if generation is not None:
        body["failed_generation"] = generation
    return httpx2.Response(status, json={"error": body})


def test_openai_an_answer_the_service_rejected_as_invalid_json_is_repairable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = Recorder(service_error(400, "json_validate_failed", '{"intent": "secret-answer'))
    recorder = LLMCallRecorder()

    with caplog.at_level(logging.DEBUG), pytest.raises(LLMMalformedOutputError) as info:
        generate(make_openai(transport, max_retries=2), REQUEST, RouteDecision, recorder=recorder)

    assert info.value.issues == [
        {"path": "", "code": "malformed_json", "message": "The answer was not valid JSON."}
    ]
    [record] = recorder.drain()
    assert (record.status, record.error_code) == ("error", "LLM_MALFORMED_OUTPUT")
    assert len(transport.requests) == 1  # a 400 is not retried by the SDK
    _assert_safe(info.value, caplog)
    for text in (str(info.value), repr(info.value), caplog.text):
        assert "secret-answer" not in text  # the rejected answer is never read or logged


@pytest.mark.parametrize(
    ("status", "code", "kept"),
    [
        (413, "request_too_large", "request_too_large"),
        (400, "model_decommissioned", "model_decommissioned"),
        (400, "not an identifier!", None),
        (400, "x" * 65, None),
        (404, None, None),
    ],
)
def test_openai_a_rejected_request_keeps_only_its_status_and_code(
    status: int, code: str | None, kept: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(LLMRequestError) as info:
        make_openai(Recorder(service_error(status, code))).complete(REQUEST)

    assert info.value.details == {"http_status": status, "provider_code": kept}
    assert f"llm_request_rejected: HTTP {status}, provider code {kept}" in caplog.text
    _assert_safe(info.value, caplog)


@pytest.mark.parametrize(
    ("content", "finish_reason", "expected"),
    [
        ("not json at all", "stop", LLMMalformedOutputError),
        ('{"intent": "admin", "reason": "x"}', "stop", LLMSchemaValidationError),
        (ROUTE_JSON[:20], "length", LLMOutputTooLongError),
        (ROUTE_JSON, "content_filter", LLMRefusalError),
    ],
)
def test_openai_unusable_answers(
    content: str, finish_reason: str, expected: type[Exception]
) -> None:
    provider = make_openai(
        Recorder(openai_completion(content=content, finish_reason=finish_reason))
    )

    with pytest.raises(expected):
        generate(provider, REQUEST, RouteDecision)
