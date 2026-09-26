"""Provider selection: the ONLY place that branches on ``LLM_PROVIDER``.

Everything else depends on the ``LLMProvider`` protocol (architecture test).
"""

from app.core.config import Settings
from app.llm.base import LLMProvider
from app.llm.errors import LLMNotConfiguredError
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.fake import FakeLLMProvider, Responder
from app.llm.providers.openai_compatible import OpenAICompatibleProvider


def build_llm_provider(
    settings: Settings, *, fake_responder: Responder | None = None
) -> LLMProvider:
    if settings.llm_provider == "fake":
        return FakeLLMProvider(responder=fake_responder)

    # Settings validation already requires these; re-check so a hand-built Settings
    # object can never produce a half-configured provider.
    if settings.llm_model is None or settings.llm_api_key is None:
        raise LLMNotConfiguredError()
    api_key = settings.llm_api_key.get_secret_value()

    if settings.llm_provider == "anthropic":
        return AnthropicProvider(
            api_key=api_key,
            model=settings.llm_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            base_url=settings.llm_base_url,
            effort=settings.llm_effort,
        )
    if settings.llm_provider == "openai_compatible":
        if settings.llm_base_url is None:
            raise LLMNotConfiguredError()
        return OpenAICompatibleProvider(
            api_key=api_key,
            model=settings.llm_model,
            base_url=settings.llm_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            response_format=settings.llm_openai_response_format,
            temperature=settings.llm_temperature,
        )
    raise LLMNotConfiguredError(
        f"Unknown LLM provider {settings.llm_provider!r}"
    )  # pragma: no cover
