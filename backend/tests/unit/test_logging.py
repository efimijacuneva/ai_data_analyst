import json
import logging
import sys

import pytest

from app.core.logging import (
    REDACTED,
    ConsoleFormatter,
    JsonFormatter,
    bind_context,
    configure_logging,
    redact,
    request_id_var,
    scrub_exception_text,
)


def _record(message: str = "hello", **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("test.logger", logging.INFO, __file__, 1, message, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_emits_valid_json_with_standard_fields() -> None:
    payload = json.loads(JsonFormatter().format(_record("dataset uploaded", rows=42)))

    assert payload["message"] == "dataset uploaded"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.logger"
    assert payload["rows"] == 42
    assert payload["timestamp"].endswith("+00:00")


def test_context_is_attached_and_reset_after_block() -> None:
    with bind_context(request_id="req-1", analysis_id="an-1", step="planning"):
        inside = json.loads(JsonFormatter().format(_record()))
    outside = json.loads(JsonFormatter().format(_record()))

    assert inside["request_id"] == "req-1"
    assert inside["analysis_id"] == "an-1"
    assert inside["step"] == "planning"
    assert "request_id" not in outside
    assert request_id_var.get() is None


def test_bind_context_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError, match="Unknown log context keys"), bind_context(colour="x"):
        pass


def test_sensitive_extra_fields_are_redacted_recursively() -> None:
    record = _record(
        "login attempt",
        password="hunter2",
        payload={"email": "a@b.c", "api_key": "sk-123", "nested": [{"Authorization": "Bearer x"}]},
    )

    output = JsonFormatter().format(record)
    payload = json.loads(output)

    assert payload["password"] == REDACTED
    assert payload["payload"]["email"] == "a@b.c"
    assert payload["payload"]["api_key"] == REDACTED
    assert payload["payload"]["nested"][0]["Authorization"] == REDACTED
    for secret in ("hunter2", "sk-123", "Bearer x"):
        assert secret not in output


@pytest.mark.parametrize(
    "key",
    ["password", "JWT_SECRET", "access_token", "LLM_API_KEY", "aws-secret-access-key", "cookie"],
)
def test_redact_masks_sensitive_key_variants(key: str) -> None:
    assert redact({key: "value"}) == {key: REDACTED}


def test_exception_info_is_included() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
        )

    payload = json.loads(JsonFormatter().format(record))

    assert "RuntimeError: boom" in payload["exception"]


def test_console_formatter_includes_context_and_fields() -> None:
    with bind_context(request_id="req-9"):
        line = ConsoleFormatter().format(_record("hello", rows=3))

    assert "hello" in line
    assert "request_id=req-9" in line
    assert "rows=3" in line


def test_configure_logging_replaces_only_its_own_handler() -> None:
    root = logging.getLogger()
    original_level = root.level
    foreign = logging.NullHandler()
    root.addHandler(foreign)
    try:
        configure_logging("INFO", "json")
        configure_logging("WARNING", "json")

        ours = [h for h in root.handlers if getattr(h, "_ai_data_analyst_handler", False)]
        assert len(ours) == 1
        assert foreign in root.handlers
        assert root.level == logging.WARNING
        assert logging.getLogger("uvicorn.access").propagate is True
    finally:
        root.removeHandler(foreign)
        root.setLevel(original_level)


def test_database_detail_lines_are_scrubbed_from_tracebacks() -> None:
    text = (
        'IntegrityError: duplicate key value violates unique constraint "uq_users_email"\n'
        "DETAIL:  Key (email)=(alice@example.com) already exists.\n"
        "    DETAIL: Failing row contains (1, secret-cell-value).\n"
        "next line"
    )

    scrubbed = scrub_exception_text(text)

    assert "alice@example.com" not in scrubbed
    assert "secret-cell-value" not in scrubbed
    assert "uq_users_email" in scrubbed
    assert scrubbed.count(f"DETAIL: {REDACTED}") == 2
    assert scrubbed.endswith("next line")


def test_llm_sdk_and_http_client_loggers_are_quiet_at_debug_level() -> None:
    from app.core.logging import QUIET_LOGGERS

    configure_logging("DEBUG", "json")

    for name in QUIET_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("app").getEffectiveLevel() == logging.DEBUG
