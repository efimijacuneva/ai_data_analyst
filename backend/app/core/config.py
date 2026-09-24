"""Application settings loaded from environment variables.

Settings are validated once at startup, so a misconfigured deployment fails fast
instead of failing on the first request that needs the missing value.
"""

from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

AppEnv = Literal["local", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LogFormat = Literal["json", "console"]

_SUPPORTED_DB_SCHEME = "postgresql+psycopg://"
# HS256 needs a key of at least 256 bits; 32 characters is the floor, 64+ is recommended.
MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    # hide_input_in_errors: a misconfigured secret or URL must never be echoed into
    # startup error output (and from there into logs).
    model_config = SettingsConfigDict(
        case_sensitive=False, extra="ignore", hide_input_in_errors=True
    )

    app_name: str = "AI Data Analyst Platform"
    app_version: str = "0.1.0"
    app_env: AppEnv = "local"

    log_level: LogLevel = "INFO"
    log_format: LogFormat = "json"

    # Comma-separated in the environment: "http://localhost:5173,https://app.example.com"
    api_cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # repr=False keeps the connection string (it contains a password) out of logs/tracebacks.
    database_url: str = Field(repr=False)
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)

    # SecretStr: never rendered by repr/str/model_dump, so it cannot leak via logs.
    jwt_secret: SecretStr = Field(min_length=MIN_JWT_SECRET_LENGTH)
    # Pinned: tokens signed with any other algorithm (including "none") are rejected.
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)
    jwt_issuer: str = "ai-data-analyst"
    jwt_audience: str = "ai-data-analyst-api"

    @field_validator("api_cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        if not value.startswith(_SUPPORTED_DB_SCHEME):
            raise ValueError(f"DATABASE_URL must start with '{_SUPPORTED_DB_SCHEME}'")
        return value

    @model_validator(mode="after")
    def _production_safety(self) -> Self:
        if self.app_env == "production" and "*" in self.api_cors_origins:
            raise ValueError("Wildcard CORS origin is not allowed in production")
        return self


@lru_cache
def get_settings() -> Settings:
    """Settings singleton built from the process environment."""
    return Settings()  # required fields come from the environment
