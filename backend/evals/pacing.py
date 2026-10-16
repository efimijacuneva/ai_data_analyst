"""Request spacing and a token budget for real-model evaluation runs.

A free API tier limits requests per minute, tokens per minute and tokens per day, and an
evaluation run shares those limits with everything else that uses the same key.
``PacedProvider`` wraps the configured provider; before every call ``Pacer``:

1. refuses the call, before any request is made, when today's tokens (UTC) plus the call's
   estimate would exceed the daily budget (``EvaluationBudgetError``, an
   ``LLM_USAGE_LIMIT_EXCEEDED``: the workflow handles it like the application's own daily
   limit, and the runner stops without scoring the case);
2. waits for the minimum gap between requests (``requests_per_minute``);
3. waits until the tokens of the last 60 seconds plus the estimate fit ``tokens_per_minute``
   (a call estimated above the whole budget waits for an empty window).

After the call it records the tokens the provider reported (prompt + answer, reasoning
included). A call's estimate is the largest call of the same task seen so far, else a default.

The ledger is one file shared by every run in the same directory (they spend one quota), so
the day's total and the last minute's calls survive a restart. It cannot see calls made with
the same key outside the evaluation (the web app): run one thing at a time.
"""

import datetime as dt
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.llm.base import LLMProvider, LLMResponse, LLMTask, StructuredRequest
from app.llm.errors import LLMError, LLMProviderError, LLMTimeoutError
from app.services.llm_usage import LLMUsageLimitError

WINDOW_SECONDS = 60.0
COOLDOWN_SECONDS = 65.0  # after a rate limit: longer than the provider's per-minute window
LOGGED_WAIT_SECONDS = 5.0  # shorter waits (request spacing) are not worth a progress line

# Tokens of one call (prompt + answer, reasoning included) until the ledger has seen one.
# Measured on the evaluation's prompts and calibrated on gpt-oss-120b calls, rounded up.
DEFAULT_CALL_TOKENS: dict[LLMTask, int] = {
    "route": 1_000,
    "plan": 7_000,
    "ml_plan": 3_500,
    "report": 2_500,
}


@dataclass(frozen=True)
class PacingLimits:
    requests_per_minute: int = 20
    tokens_per_minute: int = 7_000
    daily_tokens: int = 150_000
    # A case starts only if this much of today's budget is left: the worst case of one case
    # (route + two plans + two summaries), so a case is not cut short by the budget.
    case_reserve: int = 20_000

    def __post_init__(self) -> None:
        if self.requests_per_minute < 1:
            raise ValueError("requests per minute must be at least 1")
        if self.tokens_per_minute < 1 or self.daily_tokens < 1:
            raise ValueError("token budgets must be at least 1")
        if not 0 <= self.case_reserve <= self.daily_tokens:
            raise ValueError("the case reserve must be between 0 and the daily token budget")


class EvaluationBudgetError(LLMUsageLimitError):
    message = (
        "The evaluation's daily token budget is spent; run the same command again tomorrow "
        "(UTC) to resume."
    )


def too_large(error: LLMError) -> bool:
    """The provider refused the request as larger than it accepts (HTTP 413; on Groq's free
    tier: larger than the whole per-minute token limit). Waiting or retrying cannot help."""
    details = error.details if isinstance(error.details, dict) else {}
    return bool(details.get("http_status") == HTTPStatus.REQUEST_ENTITY_TOO_LARGE)


def utc_day(timestamp: float) -> str:
    return dt.datetime.fromtimestamp(timestamp, dt.UTC).date().isoformat()


# --- the ledger ---------------------------------------------------------------------------------


class DayUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: int = 0
    tokens: int = 0


class LedgerState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: dict[str, DayUsage] = Field(default_factory=dict)  # UTC date -> usage
    recent: list[tuple[float, int]] = Field(default_factory=list)  # (time, tokens), last minute
    last_request_at: float | None = None
    largest_call: dict[str, int] = Field(default_factory=dict)  # task -> tokens


class UsageLedger:
    """Requests and tokens per UTC day, the last minute's calls and the largest call per task.

    Saved after every call (written to a temporary file, then renamed); ``path=None`` keeps it
    in memory only."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.state = LedgerState()
        if path is not None and path.exists():
            self.state = LedgerState.model_validate_json(path.read_text(encoding="utf-8"))

    def day(self, day: str) -> DayUsage:
        return self.state.days.get(day, DayUsage())

    def record(self, *, at: float, task: LLMTask, tokens: int) -> None:
        usage = self.state.days.setdefault(utc_day(at), DayUsage())
        usage.requests += 1
        usage.tokens += tokens
        recent = [(t, n) for t, n in self.state.recent if t > at - WINDOW_SECONDS]
        self.state.recent = [*recent, (at, tokens)]
        if tokens > self.state.largest_call.get(task, 0):
            self.state.largest_call[task] = tokens
        self.save()

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(self.path.name + ".tmp")
        partial.write_text(self.state.model_dump_json(indent=2), encoding="utf-8")
        partial.replace(self.path)


# --- pacing -------------------------------------------------------------------------------------


class Pacer:
    def __init__(
        self,
        ledger: UsageLedger,
        limits: PacingLimits | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.limits = limits or PacingLimits()
        self._clock = clock
        self._sleep = sleep
        self._log = log

    def estimate(self, task: LLMTask) -> int:
        return self.ledger.state.largest_call.get(task, DEFAULT_CALL_TOKENS[task])

    def used_today(self) -> DayUsage:
        return self.ledger.day(utc_day(self._clock()))

    def remaining_today(self) -> int:
        return max(self.limits.daily_tokens - self.used_today().tokens, 0)

    def can_start_case(self) -> bool:
        return self.remaining_today() >= self.limits.case_reserve

    def before_call(self, task: LLMTask) -> None:
        """Wait until the call fits the per-minute limits; refuse it if it does not fit today."""
        estimate = self.estimate(task)
        if estimate > self.remaining_today():
            raise EvaluationBudgetError()
        now = self._clock()
        spacing = self._spacing_wait(now)
        window = self._window_wait(now, estimate)
        wait = max(spacing, window)
        if wait > 0:
            if wait >= LOGGED_WAIT_SECONDS:
                reason = "per-minute token budget" if window >= spacing else "request spacing"
                self._say(f"  waiting {wait:.0f} s ({reason}) before the {task} call")
            self._sleep(wait)
        self.ledger.state.last_request_at = self._clock()

    def after_call(self, task: LLMTask, tokens: int) -> None:
        self.ledger.record(at=self._clock(), task=task, tokens=tokens)

    def cool_down(self) -> None:
        self._say(f"  pausing {COOLDOWN_SECONDS:.0f} s before running the case once more")
        self._sleep(COOLDOWN_SECONDS)

    def call_failed(self, task: LLMTask, error: LLMError) -> None:
        """Say why a call failed: its code, and the provider's status and error code if the
        provider named them (never its message)."""
        details = error.details if isinstance(error.details, dict) else {}
        named = [
            f"HTTP {details['http_status']}" if details.get("http_status") else "",
            str(details.get("provider_code") or ""),
        ]
        reason = ", ".join(part for part in named if part)
        self._say(f"  the {task} call failed: {error.code}" + (f" ({reason})" if reason else ""))

    def _spacing_wait(self, now: float) -> float:
        last = self.ledger.state.last_request_at
        if last is None:
            return 0.0
        return max(last + WINDOW_SECONDS / self.limits.requests_per_minute - now, 0.0)

    def _window_wait(self, now: float, estimate: int) -> float:
        """Seconds until the last minute's tokens plus ``estimate`` fit the budget: the oldest
        calls leave the window first (all of them, for a call larger than the budget)."""
        calls = sorted((t, n) for t, n in self.ledger.state.recent if t > now - WINDOW_SECONDS)
        used = sum(n for _, n in calls)
        wait = 0.0
        for at, tokens in calls:
            if used + estimate <= self.limits.tokens_per_minute:
                break
            used -= tokens
            wait = at + WINDOW_SECONDS - now
        return max(wait, 0.0)

    def _say(self, message: str) -> None:
        if self._log is not None:
            self._log(message)


class PacedProvider:
    """An LLMProvider whose calls are paced and charged to the evaluation's token budget."""

    def __init__(self, inner: LLMProvider, pacer: Pacer) -> None:
        self._inner = inner
        self._pacer = pacer
        self.too_large_requests = 0  # refused as larger than the provider accepts
        # Real milliseconds each call spent waiting for the pacer, in call order (one per
        # call, also for a refused one): the call's recorded latency includes this wait.
        self.waits_ms: list[float] = []

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def model(self) -> str:
        return self._inner.model

    def complete(self, request: StructuredRequest) -> LLMResponse:
        started = time.perf_counter()
        try:
            self._pacer.before_call(request.task)  # may refuse: then no request is made
        finally:
            self.waits_ms.append(round((time.perf_counter() - started) * 1000, 2))
        spent = self._pacer.estimate(request.task)  # unless the provider reports its usage
        try:
            response = self._inner.complete(request)
        except LLMError as exc:
            self._pacer.call_failed(request.task, exc)
            if too_large(exc):
                self.too_large_requests += 1
            # Refused before any answer was generated (rate limit, credentials, bad request)
            # costs nothing. A timeout (the answer may have been generated after the client
            # gave up) and an answer the service rejected as invalid JSON (it was generated)
            # count the estimate.
            if isinstance(exc, LLMProviderError) and not isinstance(exc, LLMTimeoutError):
                spent = 0
            raise
        else:
            if response.usage.total_tokens is not None:
                spent = response.usage.total_tokens
            return response
        finally:
            self._pacer.after_call(request.task, spent)
