"""LLM errors mapped to safe application errors.

Provider exceptions (SDK errors) never leave the provider modules: they are converted
into these classes, whose messages are fixed strings. No API key, header, request
body, prompt or raw provider message is ever carried to logs or clients.
"""

from http import HTTPStatus

from app.core.errors import AppError


class LLMError(AppError):
    """Base class; ``retryable`` informs callers (the SDKs already retried transient ones)."""

    status_code = HTTPStatus.BAD_GATEWAY
    code = "LLM_ERROR"
    message = "The language model request failed."
    retryable = False


# --- provider / transport failures ------------------------------------------------------------


class LLMProviderError(LLMError):
    pass


class LLMNotConfiguredError(LLMProviderError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "LLM_NOT_CONFIGURED"
    message = "The language model provider is not configured."


class LLMAuthenticationError(LLMProviderError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "LLM_AUTHENTICATION_FAILED"
    message = "The language model provider rejected the configured credentials."


class LLMTimeoutError(LLMProviderError):
    status_code = HTTPStatus.GATEWAY_TIMEOUT
    code = "LLM_TIMEOUT"
    message = "The language model did not respond in time."
    retryable = True


class LLMRateLimitError(LLMProviderError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "LLM_RATE_LIMITED"
    message = "The language model provider is rate limiting requests; try again later."
    retryable = True


class LLMUnavailableError(LLMProviderError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "LLM_UNAVAILABLE"
    message = "The language model provider is unavailable."
    retryable = True


class LLMRequestError(LLMProviderError):
    """Non-retryable 4xx other than auth/rate limit (e.g. unknown model, bad parameter)."""

    status_code = HTTPStatus.BAD_GATEWAY
    code = "LLM_REQUEST_FAILED"
    message = "The language model provider rejected the request."


# --- output failures (the model answered, but not usably) ---------------------------------------


class LLMOutputError(LLMError):
    """Repairable in a bounded loop: the next attempt gets the issues as feedback."""

    status_code = HTTPStatus.UNPROCESSABLE_ENTITY
    code = "LLM_OUTPUT_INVALID"
    message = "The language model returned an unusable answer."

    def __init__(
        self, message: str | None = None, *, issues: list[dict[str, str]] | None = None
    ) -> None:
        super().__init__(message)
        self.issues = issues or []


class LLMMalformedOutputError(LLMOutputError):
    code = "LLM_MALFORMED_OUTPUT"
    message = "The language model did not return valid JSON."


class LLMOutputTooLongError(LLMOutputError):
    code = "LLM_OUTPUT_TOO_LONG"
    message = "The language model's answer exceeded the allowed size."


class LLMSchemaValidationError(LLMOutputError):
    """Valid JSON of the wrong shape, for any task (route, plan, ml_plan, report).

    The code is task-neutral; ``parse_output`` words the message for the task. It is not
    INVALID_ANALYSIS_PLAN, which means a well-formed plan that fails the dataset's rules.
    """

    code = "LLM_SCHEMA_MISMATCH"
    message = "The language model's answer did not match the required structure."


class LLMRefusalError(LLMError):
    status_code = HTTPStatus.UNPROCESSABLE_ENTITY
    code = "LLM_REFUSED"
    message = "The language model declined to answer this request."
