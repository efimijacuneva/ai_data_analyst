"""Deterministic, offline LLM provider for tests and key-less demos. Never uses the network.

Replies come from a per-task script (consumed in order; the last reply repeats) or a
responder callable. A reply may be:

* ``str``            - raw text (may deliberately be malformed JSON)
* ``dict``/model     - serialized to JSON
* ``LLMResponse``    - returned as is (e.g. to simulate truncation or refusal)
* ``Exception``      - raised (e.g. ``LLMTimeoutError``)

Token usage is a deterministic estimate (characters / 4), labelled by model name.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from app.llm.base import LLMResponse, LLMTask, LLMUsage, StructuredRequest

FakeReply = str | Mapping[str, Any] | BaseModel | LLMResponse | Exception
Responder = Callable[[StructuredRequest], FakeReply]


class FakeLLMProvider:
    def __init__(
        self,
        *,
        script: Mapping[LLMTask, Sequence[FakeReply]] | None = None,
        responder: Responder | None = None,
        model: str = "fake-model",
    ) -> None:
        self._script = {task: list(replies) for task, replies in (script or {}).items()}
        self._responder = responder
        self._model = model
        self.requests: list[StructuredRequest] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return self._model

    def complete(self, request: StructuredRequest) -> LLMResponse:
        self.requests.append(request)
        reply = self._next_reply(request)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, LLMResponse):
            return reply
        if isinstance(reply, BaseModel):
            text = reply.model_dump_json()
        elif isinstance(reply, Mapping):
            text = json.dumps(reply)
        else:
            text = reply
        return LLMResponse(
            text=text,
            stop_reason="complete",
            usage=LLMUsage(
                input_tokens=(len(request.system) + len(request.user)) // 4,
                output_tokens=len(text) // 4,
            ),
        )

    def _next_reply(self, request: StructuredRequest) -> FakeReply:
        replies = self._script.get(request.task)
        if replies:
            count = sum(1 for r in self.requests if r.task == request.task)
            return replies[min(count, len(replies)) - 1]
        if self._responder is not None:
            return self._responder(request)
        raise AssertionError(f"FakeLLMProvider has no reply for task {request.task!r}")
