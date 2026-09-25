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

    # --- Object storage (S3 API) ---------------------------------------------
    aws_region: str = "eu-central-1"
    aws_s3_bucket: str = Field(min_length=3, max_length=63)
    # Set only for S3-compatible emulators (local SeaweedFS). Unset on AWS.
    s3_endpoint_url: str | None = None
    # Static keys are for the local emulator only; on AWS the IAM role is used.
    aws_access_key_id: SecretStr | None = None
    aws_secret_access_key: SecretStr | None = None
    s3_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    s3_read_timeout_seconds: int = Field(default=60, ge=1, le=600)
    s3_max_attempts: int = Field(default=3, ge=1, le=10)

    # --- Dataset ingestion ----------------------------------------------------
    max_upload_size_mb: int = Field(default=50, ge=1, le=1024)
    dataset_max_rows: int = Field(default=1_000_000, ge=1)
    dataset_max_columns: int = Field(default=500, ge=1, le=10_000)
    # Above this many rows, distribution statistics are computed on a seeded sample.
    profile_sample_rows: int = Field(default=200_000, ge=1_000)

    # --- Analytical engine (Phase 4; rationale in docs/analytics-engine.md) -----
    # Rows an API response / planner can receive. Larger results must be aggregated,
    # filtered or explicitly limited (top-N); they are never silently cut off.
    analysis_max_result_rows: int = Field(default=1000, ge=1, le=100_000)
    analysis_max_result_columns: int = Field(default=50, ge=1, le=500)
    analysis_max_plan_operations: int = Field(default=50, ge=1, le=500)
    analysis_query_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    analysis_memory_limit_mb: int = Field(default=512, ge=64, le=16_384)
    analysis_threads: int = Field(default=2, ge=1, le=32)

    # --- Agent workflow (Phase 5) ---------------------------------------------------
    # "deterministic": the catalog planner (no LLM). Phase 6 adds LLM-backed planners.
    agent_planner: Literal["deterministic"] = "deterministic"
    # Plan -> validate rounds. 1 = no repair loop (a deterministic planner cannot repair);
    # Phase 6 raises it so an LLM can fix a rejected plan using the validator's feedback.
    agent_max_planning_attempts: int = Field(default=1, ge=1, le=3)

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @field_validator("s3_endpoint_url", "aws_access_key_id", "aws_secret_access_key", mode="before")
    @classmethod
    def _empty_as_none(cls, value: object) -> object:
        # `AWS_ACCESS_KEY_ID=` in an env file means "not set", not "empty key".
        return None if isinstance(value, str) and not value.strip() else value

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
        if (self.aws_access_key_id is None) != (self.aws_secret_access_key is None):
            raise ValueError("Set both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or neither")
        if self.app_env == "production" and self.aws_access_key_id is not None:
            raise ValueError("Static AWS keys are not allowed in production; use an IAM role")
        return self


@lru_cache
def get_settings() -> Settings:
    """Settings singleton built from the process environment."""
    return Settings()  # required fields come from the environment
