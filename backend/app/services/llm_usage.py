"""Per-user daily limit on language-model calls (runaway-cost protection).

This module only counts; it makes no call. The API uses it at job submission (the API
never imports the LLM layer), and ``app.llm.usage.UsageLimitedProvider`` uses it in the
worker before every call.

A call is one ``provider.complete`` request made by the application: routing, a planning
attempt, a narrative attempt. (Transport retries inside the provider SDK are not counted
separately.) Only real providers are limited: the offline fake provider costs nothing and
is never wrapped.

The limit is enforced twice, both times *before* any call is made:

* at job submission (``LLMUsageLimiter.check``): an account already at its limit gets
  ``429 LLM_USAGE_LIMIT_EXCEEDED`` instead of a queued job that would fail;
* before every call (``app.llm.usage.UsageLimitedProvider``): the counter is incremented
  first and the call is refused once the day's count exceeds the limit, so concurrent jobs
  cannot overshoot it.

Counts are per UTC day in the shared counter store (the broker's Redis). If the store is
unreachable the call is refused as ``LLM_USAGE_UNAVAILABLE`` (fail closed, retried like
other transient failures): this limit protects money, so it never silently lapses.
"""

import datetime as dt
import logging
import uuid
from collections.abc import Callable
from http import HTTPStatus

from app.core.counters import CounterStore, CounterStoreError
from app.llm.errors import LLMError, LLMProviderError

logger = logging.getLogger(__name__)

# A day's counter outlives its day, so a late call near midnight still finds it.
USAGE_WINDOW_SECONDS = 2 * 24 * 3600


class LLMUsageLimitError(LLMError):
    status_code = HTTPStatus.TOO_MANY_REQUESTS
    code = "LLM_USAGE_LIMIT_EXCEEDED"
    message = (
        "This account has reached its daily limit of language model requests. "
        "Try again tomorrow (UTC)."
    )


class LLMUsageUnavailableError(LLMProviderError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "LLM_USAGE_UNAVAILABLE"
    message = "The language model usage limit could not be checked. Try again later."


def _utc_today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


class LLMUsageLimiter:
    def __init__(
        self,
        store: CounterStore,
        daily_limit: int,
        *,
        today: Callable[[], dt.date] = _utc_today,
    ) -> None:
        self._store = store
        self.daily_limit = daily_limit
        self._today = today

    @property
    def enabled(self) -> bool:
        return self.daily_limit > 0

    def _key(self, user_id: uuid.UUID) -> str:
        return f"llm-calls:{user_id}:{self._today().isoformat()}"

    def used(self, user_id: uuid.UUID) -> int:
        try:
            count, _ = self._store.get(self._key(user_id))
        except CounterStoreError:
            raise LLMUsageUnavailableError() from None
        return count

    def check(self, user_id: uuid.UUID) -> None:
        """Refuse new work for an account that has already used its daily calls."""
        if self.enabled and self.used(user_id) >= self.daily_limit:
            logger.info("llm_usage_limit_reached", extra={"user_id": str(user_id)})
            raise LLMUsageLimitError()

    def consume(self, user_id: uuid.UUID) -> None:
        """Count one call for ``user_id``; refuse it if that exceeds the daily limit."""
        if not self.enabled:
            return
        try:
            count = self._store.increment(self._key(user_id), USAGE_WINDOW_SECONDS)
        except CounterStoreError:
            raise LLMUsageUnavailableError() from None
        if count > self.daily_limit:
            logger.info("llm_usage_limit_reached", extra={"user_id": str(user_id)})
            raise LLMUsageLimitError()
