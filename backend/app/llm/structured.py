"""The single path from an LLM response to a validated Pydantic object.

    provider.complete(request)            (transport; retries transient errors)
      -> stop reason check                  (truncated / refused)
      -> size limit                         (reject oversized answers)
      -> json.loads                         (malformed -> LLMMalformedOutputError)
      -> null / absent equivalences         (see absent_for_null; nothing else changes)
      -> OutputModel.model_validate(...)    (strict; no guessing, no coercion)

Every call produces an ``LLMCallRecord`` (safe usage metadata for logs, the workflow
state and Langfuse). Prompts and completions are never logged.
"""

import json
import logging
import time
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, ValidationError

from app.llm.base import LLMProvider, LLMTask, LLMUsage, StructuredRequest
from app.llm.errors import (
    LLMError,
    LLMMalformedOutputError,
    LLMOutputTooLongError,
    LLMRefusalError,
    LLMSchemaValidationError,
)

logger = logging.getLogger(__name__)

MAX_RESPONSE_CHARS = 20_000  # far above any valid plan/route/narrative; bounds parsing work
MAX_ISSUES = 20
SCHEMA_MISMATCH_MESSAGES: dict[LLMTask, str] = {
    "route": "The language model's routing decision did not match the required structure.",
    "plan": "The language model's analysis plan did not match the required structure.",
    "ml_plan": "The language model's ML plan did not match the required structure.",
    "report": "The language model's summary did not match the required structure.",
}


class LLMUsageRecord(BaseModel):
    """Token counts reported by the provider (None if it reported none).

    Same shape as Langfuse's ``usage_details`` (input/output/total).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: int | None = None
    output: int | None = None
    total: int | None = None


class LLMCallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task: LLMTask
    provider: str
    model: str
    prompt_version: str
    attempt: int
    status: Literal["ok", "error"]
    error_code: str | None = None
    latency_ms: float
    usage: LLMUsageRecord = LLMUsageRecord()


@dataclass(frozen=True)
class LLMCallStart:
    """What is known when a call begins (metadata only; never the prompt)."""

    task: LLMTask
    provider: str
    model: str
    prompt_version: str
    attempt: int
    max_output_tokens: int


class LLMCallListener(Protocol):
    """Observer of LLM calls (tracing). Implementations must not raise; the
    recorder still isolates them, so an observer can never fail a call."""

    def llm_call_started(self, call: LLMCallStart) -> None: ...

    def llm_call_finished(self, record: LLMCallRecord) -> None: ...


class LLMCallRecorder:
    """Collects the records of one workflow run (nodes drain it into the state) and
    notifies an optional listener as calls start and finish."""

    def __init__(self) -> None:
        self._records: list[LLMCallRecord] = []
        self.listener: LLMCallListener | None = None

    def started(self, call: LLMCallStart) -> None:
        if self.listener is not None:
            self._notify(self.listener.llm_call_started, call)

    def add(self, record: LLMCallRecord) -> None:
        self._records.append(record)
        if self.listener is not None:
            self._notify(self.listener.llm_call_finished, record)

    @staticmethod
    def _notify(callback: Callable[[Any], None], payload: Any) -> None:
        try:
            callback(payload)
        except Exception as exc:  # observability must never fail an LLM call
            logger.warning("llm_call_listener_failed", extra={"error_type": type(exc).__name__})

    def drain(self) -> list[LLMCallRecord]:
        records, self._records = self._records, []
        return records


@dataclass(frozen=True)
class StructuredResult[T: BaseModel]:
    value: T
    record: LLMCallRecord


def generate[T: BaseModel](
    provider: LLMProvider,
    request: StructuredRequest,
    output_model: type[T],
    *,
    attempt: int = 1,
    recorder: LLMCallRecorder | None = None,
) -> StructuredResult[T]:
    if recorder is not None:
        recorder.started(
            LLMCallStart(
                task=request.task,
                provider=provider.name,
                model=provider.model,
                prompt_version=request.prompt_version,
                attempt=attempt,
                max_output_tokens=request.max_output_tokens,
            )
        )
    started = time.perf_counter()
    usage = LLMUsage()
    try:
        response = provider.complete(request)
        usage = response.usage
        value = parse_output(response.text, response.stop_reason, output_model, task=request.task)
    except LLMError as exc:
        _record(provider, request, attempt, started, usage, recorder, error_code=exc.code)
        raise
    record = _record(provider, request, attempt, started, usage, recorder, error_code=None)
    return StructuredResult(value=value, record=record)


def parse_output[T: BaseModel](
    text: str, stop_reason: str, output_model: type[T], *, task: LLMTask | None = None
) -> T:
    if stop_reason == "refused":
        raise LLMRefusalError()
    if stop_reason == "max_tokens" or len(text) > MAX_RESPONSE_CHARS:
        raise LLMOutputTooLongError(
            issues=[
                {
                    "path": "",
                    "code": "output_too_long",
                    "message": "The answer exceeded the output limit; return a smaller answer.",
                }
            ]
        )
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        raise LLMMalformedOutputError(
            issues=[
                {"path": "", "code": "malformed_json", "message": "The answer was not valid JSON."}
            ]
        ) from None
    try:
        return output_model.model_validate(absent_for_null(output_model, data), strict=True)
    except ValidationError as exc:
        message = SCHEMA_MISMATCH_MESSAGES[task] if task is not None else None
        raise LLMSchemaValidationError(message, issues=validation_issues(exc)) from None


def absent_for_null(model: type[BaseModel], data: Any) -> Any:
    """Two equivalences in a model's answer, and nothing else:

    * ``null`` in an optional list field means the field was left out (its default, an
      empty list, applies). Models write ``"having": null`` for "no conditions" where the
      schema asks for a list; rejecting the whole plan for it cost a second call;
    * a field that allows ``null`` but was left out is ``null``.

    Recursive through nested models (a plan, its aggregations). Any other value is passed on
    unchanged to the strict validation: a wrong type, a ``null`` in a required list, or a
    missing field that does not allow ``null`` are still rejected. Only model answers go
    through here; plans sent to the API are validated as they are.
    """
    if not isinstance(data, dict):
        return data
    result = dict(data)
    for name, field in model.model_fields.items():
        key = field.alias or name
        annotation = field.annotation
        if key not in result:
            if field.is_required() and _allows_none(annotation):
                result[key] = None
            continue
        value = result[key]
        if value is None:
            if not field.is_required() and _is_list(annotation) and not _allows_none(annotation):
                del result[key]
            continue
        nested = _single_model(annotation)
        if nested is None:
            continue
        if isinstance(value, list) and _is_list(annotation):
            result[key] = [absent_for_null(nested, item) for item in value]
        elif isinstance(value, dict):
            result[key] = absent_for_null(nested, value)
    return result


def _strip(annotation: Any) -> Any:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return annotation


def _members(annotation: Any) -> tuple[Any, ...]:
    annotation = _strip(annotation)
    if get_origin(annotation) in (Union, types.UnionType):
        return tuple(_strip(arg) for arg in get_args(annotation))
    return (annotation,)


def _allows_none(annotation: Any) -> bool:
    return type(None) in _members(annotation)


def _is_list(annotation: Any) -> bool:
    return any(get_origin(member) is list for member in _members(annotation))


def _single_model(annotation: Any) -> type[BaseModel] | None:
    """The one model class a field holds (directly, optionally, or as list items), if any."""
    candidates = [m for m in _members(annotation) if m is not type(None)]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    if get_origin(candidate) is list:
        items = [m for m in _members(get_args(candidate)[0]) if m is not type(None)]
        candidate = items[0] if len(items) == 1 else None
    if isinstance(candidate, type) and issubclass(candidate, BaseModel):
        return candidate
    return None


def validation_issues(exc: ValidationError) -> list[dict[str, str]]:
    """Location, type and message only: never the offending input value."""
    return [
        {
            "path": ".".join(str(part) for part in err["loc"]),
            "code": str(err["type"]),
            "message": str(err["msg"]),
        }
        for err in exc.errors(include_input=False, include_url=False)
    ][:MAX_ISSUES]


def _record(
    provider: LLMProvider,
    request: StructuredRequest,
    attempt: int,
    started: float,
    usage: LLMUsage,
    recorder: LLMCallRecorder | None,
    *,
    error_code: str | None,
) -> LLMCallRecord:
    record = LLMCallRecord(
        task=request.task,
        provider=provider.name,
        model=provider.model,
        prompt_version=request.prompt_version,
        attempt=attempt,
        status="error" if error_code else "ok",
        error_code=error_code,
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
        usage=LLMUsageRecord(
            input=usage.input_tokens, output=usage.output_tokens, total=usage.total_tokens
        ),
    )
    if recorder is not None:
        recorder.add(record)
    # Metadata only: no prompt, no completion, no key.
    logger.info("llm_call_completed", extra=record.model_dump())
    return record
