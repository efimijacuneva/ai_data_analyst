import pytest
from pydantic import ValidationError

from app.core.config import Settings
from tests.conftest import UNREACHABLE_DATABASE_URL


def test_cors_origins_are_parsed_from_comma_separated_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("API_CORS_ORIGINS", "http://a.example, http://b.example ,")

    settings = Settings()

    assert settings.api_cors_origins == ["http://a.example", "http://b.example"]


def test_log_level_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("LOG_LEVEL", "debug")

    assert Settings().log_level == "DEBUG"


def test_database_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_database_url_must_use_psycopg_driver() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+psycopg://"):
        Settings(database_url="sqlite:///app.db")


def test_database_url_is_hidden_from_repr() -> None:
    settings = Settings(database_url="postgresql+psycopg://user:s3cr3t-value@db:5432/app")

    assert "s3cr3t-value" not in repr(settings)
    assert "s3cr3t-value" not in str(settings)


def test_wildcard_cors_is_rejected_in_production() -> None:
    with pytest.raises(ValidationError, match="Wildcard CORS"):
        Settings(
            app_env="production", database_url=UNREACHABLE_DATABASE_URL, api_cors_origins=["*"]
        )


def test_wildcard_cors_is_allowed_locally() -> None:
    settings = Settings(
        app_env="local", database_url=UNREACHABLE_DATABASE_URL, api_cors_origins=["*"]
    )

    assert settings.api_cors_origins == ["*"]
