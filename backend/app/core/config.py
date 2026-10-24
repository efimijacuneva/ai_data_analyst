"""Application settings loaded from environment variables.

Settings are validated once at startup, so a misconfigured deployment fails fast
instead of failing on the first request that needs the missing value.
"""

from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_network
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
    # Swagger UI (/docs), ReDoc (/redoc) and /openapi.json. Unset: served, except with
    # APP_ENV=production, where the API surface is not advertised unless explicitly enabled.
    api_docs_enabled: bool | None = None

    # repr=False keeps the connection string (it contains a password) out of logs/tracebacks.
    database_url: str = Field(repr=False)
    # Migrations only (the one-shot migrate service): the schema owner's connection, so the
    # API and the workers can run as a role that cannot change the schema. Unset = DATABASE_URL.
    migration_database_url: str | None = Field(default=None, repr=False)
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

    # --- Analytical engine (rationale in docs/analytics-engine.md) --------------
    # Rows an API response / planner can receive. Larger results must be aggregated,
    # filtered or explicitly limited (top-N); they are never silently cut off.
    analysis_max_result_rows: int = Field(default=1000, ge=1, le=100_000)
    analysis_max_result_columns: int = Field(default=50, ge=1, le=500)
    analysis_max_plan_operations: int = Field(default=50, ge=1, le=500)
    analysis_query_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    analysis_memory_limit_mb: int = Field(default=512, ge=64, le=16_384)
    analysis_threads: int = Field(default=2, ge=1, le=32)

    # --- Agent workflow --------------------------------------------------------------
    # "llm": route, plan and narrate through the configured LLM provider (the "fake"
    # provider needs no API key). "deterministic": the catalog planner, no LLM.
    agent_planner: Literal["llm", "deterministic"] = "llm"
    # Plan -> validate rounds. 2 = one repair attempt using the validator's feedback.
    agent_max_planning_attempts: int = Field(default=2, ge=1, le=3)
    # LLM-written narrative for the report (grounding-checked, fact-only fallback).
    agent_report_narrative: bool = True

    # --- LLM provider (see docs/agents.md) ----------------------------------------------
    llm_provider: Literal["fake", "anthropic", "openai_compatible"] = "fake"
    llm_model: str | None = Field(default=None, max_length=200)
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = Field(default=None, max_length=500)
    # Per HTTP request. The SDKs retry only transient failures (connection, 408/409/429/5xx).
    llm_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    llm_max_retries: int = Field(default=2, ge=0, le=3)
    # API ceiling per call (includes any model reasoning tokens); outputs are small.
    llm_max_output_tokens: int = Field(default=4096, ge=256, le=16_000)
    # OpenAI-compatible only: current Claude models reject sampling parameters.
    llm_temperature: float | None = Field(default=None, ge=0, le=2)
    # Anthropic only (output_config.effort); unset = model default.
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    # OpenAI-compatible: "json_schema" (schema-constrained) or "json_object" (JSON mode).
    llm_openai_response_format: Literal["json_schema", "json_object"] = "json_schema"

    # --- ML engine and MLflow (rationale in docs/ml-pipeline.md) ----------------------
    # Unset = ML training/inference unavailable (503 ML_TRACKING_NOT_CONFIGURED). Compose
    # points it at the local MLflow server; tests use a temporary SQLite store or a fake.
    mlflow_tracking_uri: str | None = Field(default=None, max_length=500)
    mlflow_experiment_name: str = Field(default="ai-data-analyst", min_length=1, max_length=200)
    # Only for file/SQLite tracking stores (tests, local tools); the server decides otherwise.
    mlflow_artifact_location: str | None = Field(default=None, max_length=500)
    mlflow_request_timeout_seconds: int = Field(default=30, ge=1, le=300)
    mlflow_max_retries: int = Field(default=2, ge=0, le=5)
    ml_max_rows: int = Field(default=50_000, ge=100, le=1_000_000)
    ml_min_rows: int = Field(default=50, ge=10, le=10_000)
    ml_max_features: int = Field(default=50, ge=1, le=200)
    ml_max_candidates: int = Field(default=3, ge=1, le=3)
    ml_max_categories: int = Field(default=50, ge=2, le=1000)
    ml_max_classes: int = Field(default=20, ge=2, le=200)
    ml_min_class_rows: int = Field(default=10, ge=3, le=1000)
    # rows x encoded columns of the training matrix: a deterministic memory proxy.
    ml_max_matrix_cells: int = Field(default=20_000_000, ge=10_000, le=500_000_000)
    ml_train_timeout_seconds: int = Field(default=120, ge=5, le=3600)
    ml_max_memory_mb: int = Field(default=2048, ge=256, le=65_536)
    ml_max_model_mb: int = Field(default=50, ge=1, le=2048)
    ml_threads: int = Field(default=2, ge=1, le=32)
    ml_random_seed: int = Field(default=42, ge=0, le=2**31 - 1)
    ml_max_prediction_rows: int = Field(default=1000, ge=1, le=100_000)
    # Verified pipelines kept in memory per process for predictions, least recently used
    # evicted first. 0 = load and verify the model from the store on every request.
    ml_model_cache_size: int = Field(default=8, ge=0, le=64)
    # Model downloads and checks running at once per process, stuck ones included: a download
    # thread that hangs cannot be killed, so it keeps its place until it ends, and no
    # replacement is started beyond this.
    ml_max_model_loads: int = Field(default=2, ge=1, le=16)
    # "process": train in a separate, killable process with a memory limit (default).
    # "inline": train in the calling process (tests only; no hard timeout).
    ml_isolation: Literal["process", "inline"] = "process"
    # The same for upload processing (parsing, the Parquet copy, profiling) and analytical
    # queries: "process" runs them in a separate process that is killed when its admission
    # slot is lost (default; required in production), "inline" in the calling process.
    data_isolation: Literal["process", "inline"] = "process"
    # Optional address-space limits for those child processes, on top of what a child starts
    # with (the preloaded libraries). 0 = no limit, the default until limits are measured on
    # the target server; exceeding one fails the operation (DATASET_LIMIT_EXCEEDED /
    # QUERY_RESOURCE_LIMIT) and the child is killed.
    upload_max_memory_mb: int = Field(default=0, ge=0, le=65_536)
    query_max_memory_mb: int = Field(default=0, ge=0, le=65_536)

    # --- LLM/agent observability: Langfuse (docs/observability.md) ---------------------
    # Off by default: the application never needs Langfuse to run. Enabled without a base
    # URL or both keys, tracing is switched off with a warning (never a startup failure).
    langfuse_enabled: bool = False
    langfuse_base_url: str | None = Field(default=None, max_length=500)
    langfuse_public_key: str | None = Field(default=None, max_length=200)
    langfuse_secret_key: SecretStr | None = None
    langfuse_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    # Bounds each export request (exports run in a background thread, never in a request).
    langfuse_timeout_seconds: int = Field(default=5, ge=1, le=60)

    # --- Background jobs: Redis + Celery (docs/jobs.md) ------------------------------------
    # Broker URL (may carry a password, hence SecretStr). Unset = job submission answers 503
    # JOB_QUEUE_UNAVAILABLE; Compose points it at the local Redis service.
    celery_broker_url: SecretStr | None = None
    # Jobs one worker process runs at a time (Celery threads pool; see docs/jobs.md).
    celery_worker_concurrency: int = Field(default=2, ge=1, le=32)
    # Soft limit: checked at every workflow node boundary; the job stops as JOB_TIMED_OUT.
    celery_task_soft_time_limit: int = Field(default=1200, ge=30, le=21_600)
    # Hard limit: a job still running after it is failed as JOB_TIMED_OUT by reconciliation,
    # whatever its worker is doing, and a late result is discarded.
    celery_task_time_limit: int = Field(default=1500, ge=60, le=43_200)
    # Retries of transient failures only (provider unavailable/rate limited/timed out,
    # database or storage briefly unreachable). Permanent failures are never retried.
    celery_task_max_retries: int = Field(default=2, ge=0, le=5)
    # A job that has not started within this time (lost message, broker down) is failed.
    job_queue_timeout_seconds: int = Field(default=3600, ge=60, le=604_800)

    # --- Abuse protection (docs/security.md, "Rate limits and quotas") ------------------------
    # Counters live in the broker's Redis (in-process without a broker). 0 disables one limit.
    rate_limit_enabled: bool = True
    # Reverse proxies whose X-Forwarded-For is trusted for the client address (CIDRs,
    # comma-separated). Empty: the socket peer is the client (no header is trusted).
    api_trusted_proxies: Annotated[list[str], NoDecode] = Field(default_factory=list)
    login_failure_window_seconds: int = Field(default=900, ge=60, le=86_400)
    login_max_failures_per_account_ip: int = Field(default=5, ge=0, le=1000)
    login_max_failures_per_account: int = Field(default=20, ge=0, le=10_000)
    login_max_failures_per_ip: int = Field(default=50, ge=0, le=100_000)
    register_max_per_ip_per_hour: int = Field(default=10, ge=0, le=10_000)
    upload_max_per_user_per_hour: int = Field(default=30, ge=0, le=10_000)
    job_submit_max_per_user_per_minute: int = Field(default=10, ge=0, le=10_000)
    query_max_per_user_per_minute: int = Field(default=60, ge=0, le=100_000)
    training_max_per_user_per_hour: int = Field(default=10, ge=0, le=10_000)
    prediction_max_per_user_per_minute: int = Field(default=60, ge=0, le=100_000)
    # Quotas (counted in PostgreSQL, not windows). 0 disables one.
    job_max_active_per_user: int = Field(default=5, ge=0, le=1000)
    dataset_max_per_user: int = Field(default=100, ge=0, le=100_000)
    dataset_max_versions: int = Field(default=50, ge=0, le=10_000)
    # Language-model calls per user per UTC day, real providers only (the fake provider is
    # never counted). Checked at job submission and before every call. 0 = unlimited.
    llm_daily_call_limit_per_user: int = Field(default=200, ge=0, le=1_000_000)

    # --- Admission control (app/core/admission.py, docs/security.md) -------------------------
    # Concurrent memory-heavy operations across the API and every worker: trainings, upload
    # processing and analytical queries each hold one of their kind's slots while they run.
    admission_enabled: bool = True
    # "redis": slots shared through the broker's Redis (required in production). "memory":
    # slots per process, only for a single process without Redis (tests, local tools).
    admission_store: Literal["redis", "memory"] = "redis"
    admission_training_slots: int = Field(default=1, ge=1, le=64)
    admission_upload_slots: int = Field(default=1, ge=1, le=64)
    admission_query_slots: int = Field(default=2, ge=1, le=64)
    # How long a request waits for a slot (then 503 SERVER_BUSY), and a job (it stops waiting
    # when cancelled). A crashed holder's slot is free again after one lease.
    admission_request_wait_seconds: int = Field(default=30, ge=0, le=600)
    admission_job_wait_seconds: int = Field(default=600, ge=0, le=3600)
    admission_lease_seconds: int = Field(default=30, ge=5, le=600)

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def docs_enabled(self) -> bool:
        if self.api_docs_enabled is not None:
            return self.api_docs_enabled
        return self.app_env != "production"

    @property
    def llm_usage_limited(self) -> bool:
        """Workflows call a real (billable) provider, and the daily limit is on."""
        return (
            self.agent_planner == "llm"
            and self.llm_provider != "fake"
            and self.llm_daily_call_limit_per_user > 0
        )

    @property
    def trusted_proxy_networks(self) -> list[IPv4Network | IPv6Network]:
        return [ip_network(cidr, strict=False) for cidr in self.api_trusted_proxies]

    @field_validator(
        "s3_endpoint_url",
        "aws_access_key_id",
        "aws_secret_access_key",
        "llm_model",
        "llm_api_key",
        "llm_base_url",
        "llm_temperature",
        "llm_effort",
        "mlflow_tracking_uri",
        "migration_database_url",
        "mlflow_artifact_location",
        "langfuse_base_url",
        "langfuse_public_key",
        "langfuse_secret_key",
        "celery_broker_url",
        "api_docs_enabled",
        mode="before",
    )
    @classmethod
    def _empty_as_none(cls, value: object) -> object:
        # `AWS_ACCESS_KEY_ID=` in an env file means "not set", not "empty key".
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("api_cors_origins", "api_trusted_proxies", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("api_trusted_proxies")
    @classmethod
    def _check_proxies(cls, value: list[str]) -> list[str]:
        for cidr in value:
            try:
                ip_network(cidr, strict=False)
            except ValueError:
                raise ValueError("API_TRUSTED_PROXIES must be IP addresses or CIDRs") from None
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("database_url", "migration_database_url")
    @classmethod
    def _check_database_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(_SUPPORTED_DB_SCHEME):
            raise ValueError(f"database URLs must start with '{_SUPPORTED_DB_SCHEME}'")
        return value

    @property
    def migrations_database_url(self) -> str:
        return self.migration_database_url or self.database_url

    @model_validator(mode="after")
    def _llm_configuration(self) -> Self:
        """Fail at startup (not on the first question) if the chosen provider is incomplete.

        Checks the non-secret settings every process shares. LLM_API_KEY is not required
        here: only the worker calls the model, so only the worker receives the key, and it
        is checked where the provider is built (app.llm.factory, at worker startup). The
        API knows which provider is configured (for the daily LLM limit) without the key.
        """
        if self.llm_provider == "fake":
            return self
        missing = [
            name
            for name, value in (
                ("LLM_MODEL", self.llm_model),
                (
                    "LLM_BASE_URL",
                    self.llm_base_url if self.llm_provider == "openai_compatible" else "-",
                ),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"LLM_PROVIDER={self.llm_provider} requires {', '.join(missing)}")
        if self.llm_provider == "anthropic" and self.llm_temperature is not None:
            raise ValueError("LLM_TEMPERATURE is not supported by the anthropic provider")
        return self

    @model_validator(mode="after")
    def _job_time_limits(self) -> Self:
        if self.celery_task_time_limit <= self.celery_task_soft_time_limit:
            raise ValueError(
                "CELERY_TASK_TIME_LIMIT must be greater than CELERY_TASK_SOFT_TIME_LIMIT"
            )
        if self.celery_task_soft_time_limit <= self.ml_train_timeout_seconds:
            raise ValueError("CELERY_TASK_SOFT_TIME_LIMIT must exceed ML_TRAIN_TIMEOUT_SECONDS")
        if (
            self.admission_job_wait_seconds + self.ml_train_timeout_seconds
            >= self.celery_task_soft_time_limit
        ):
            raise ValueError(
                "ADMISSION_JOB_WAIT_SECONDS plus ML_TRAIN_TIMEOUT_SECONDS must stay below "
                "CELERY_TASK_SOFT_TIME_LIMIT"
            )
        return self

    @model_validator(mode="after")
    def _admission_safety(self) -> Self:
        broker = self.celery_broker_url.get_secret_value() if self.celery_broker_url else ""
        if (
            self.admission_enabled
            and self.admission_store == "redis"
            and not broker.startswith(("redis://", "rediss://"))
        ):
            raise ValueError(
                "ADMISSION_STORE=redis needs a redis:// CELERY_BROKER_URL; set "
                "ADMISSION_STORE=memory for a single process without Redis"
            )
        if self.app_env != "production":
            return self
        if not self.admission_enabled:
            raise ValueError("ADMISSION_ENABLED=false is not allowed in production")
        if self.admission_store != "redis":
            raise ValueError("ADMISSION_STORE=memory is not allowed in production")
        if "inline" in (self.ml_isolation, self.data_isolation):
            raise ValueError("ML_ISOLATION and DATA_ISOLATION must be 'process' in production")
        return self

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
