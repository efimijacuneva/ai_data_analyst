"""Settings validation.

``Settings()`` reads the process environment (tested with monkeypatch).
``Settings.model_validate`` is used to feed deliberately invalid raw values; note
it *also* merges the environment, which is why conftest clears every settings
variable before each test.
"""

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from tests.conftest import TEST_JWT_SECRET, UNREACHABLE_DATABASE_URL

REQUIRED: dict[str, object] = {
    "database_url": UNREACHABLE_DATABASE_URL,
    "jwt_secret": TEST_JWT_SECRET,
    "aws_s3_bucket": "some-bucket",
}


def _validate(**values: object) -> Settings:
    return Settings.model_validate({**REQUIRED, **values})


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("AWS_S3_BUCKET", "some-bucket")
    return monkeypatch


def test_cors_origins_are_parsed_from_comma_separated_env(
    required_env: pytest.MonkeyPatch,
) -> None:
    required_env.setenv("API_CORS_ORIGINS", "http://a.example, http://b.example ,")

    assert Settings().api_cors_origins == ["http://a.example", "http://b.example"]


def test_log_level_is_case_insensitive(required_env: pytest.MonkeyPatch) -> None:
    required_env.setenv("LOG_LEVEL", "debug")

    assert Settings().log_level == "DEBUG"


def test_database_url_is_required(required_env: pytest.MonkeyPatch) -> None:
    required_env.delenv("DATABASE_URL")

    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_jwt_secret_is_required(required_env: pytest.MonkeyPatch) -> None:
    required_env.delenv("JWT_SECRET")

    with pytest.raises(ValidationError, match="jwt_secret"):
        Settings()


def test_database_url_must_use_psycopg_driver() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+psycopg://"):
        _validate(database_url="sqlite:///app.db")


def test_database_url_is_hidden_from_repr() -> None:
    settings = _validate(database_url="postgresql+psycopg://user:s3cr3t-value@db:5432/app")

    assert "s3cr3t-value" not in repr(settings)
    assert "s3cr3t-value" not in str(settings)


def test_wildcard_cors_is_rejected_in_production() -> None:
    with pytest.raises(ValidationError, match="Wildcard CORS"):
        _validate(app_env="production", api_cors_origins=["*"])


def test_wildcard_cors_is_allowed_locally() -> None:
    assert _validate(app_env="local", api_cors_origins=["*"]).api_cors_origins == ["*"]


def test_short_jwt_secret_is_rejected_without_echoing_it() -> None:
    with pytest.raises(ValidationError, match="jwt_secret") as exc_info:
        _validate(jwt_secret="short-secret-value")

    assert exc_info.value.errors()[0]["type"] == "too_short"
    assert "short-secret-value" not in str(exc_info.value)


def test_invalid_database_url_is_not_echoed() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _validate(database_url="mysql://root:hunter2-password@db/app")

    assert "hunter2-password" not in str(exc_info.value)


def test_jwt_secret_is_never_rendered() -> None:
    settings = _validate()

    for rendered in (repr(settings), str(settings), str(settings.model_dump())):
        assert TEST_JWT_SECRET not in rendered
    assert settings.jwt_secret.get_secret_value() == TEST_JWT_SECRET


@pytest.mark.parametrize("algorithm", ["none", "HS512", "RS256"])
def test_jwt_algorithm_is_pinned_to_hs256(algorithm: str) -> None:
    with pytest.raises(ValidationError, match="jwt_algorithm"):
        _validate(jwt_algorithm=algorithm)


@pytest.mark.parametrize("minutes", [0, 1441])
def test_token_lifetime_is_bounded(minutes: int) -> None:
    with pytest.raises(ValidationError, match="jwt_access_token_expire_minutes"):
        _validate(jwt_access_token_expire_minutes=minutes)


REQUIRED_S3: dict[str, object] = REQUIRED


def test_s3_keys_must_be_set_together() -> None:
    with pytest.raises(ValidationError, match="both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY"):
        Settings.model_validate({**REQUIRED_S3, "aws_access_key_id": "only-the-id"})


def test_static_aws_keys_are_rejected_in_production() -> None:
    with pytest.raises(ValidationError, match="IAM role"):
        Settings.model_validate(
            {
                **REQUIRED_S3,
                "app_env": "production",
                "aws_access_key_id": "AKIAEXAMPLE",
                "aws_secret_access_key": "example-secret",
            }
        )


def test_production_without_static_keys_uses_the_role(required_env: pytest.MonkeyPatch) -> None:
    # An env file line like `AWS_ACCESS_KEY_ID=` means "unset", not an empty key.
    required_env.setenv("APP_ENV", "production")
    required_env.setenv("AWS_S3_BUCKET", "prod-bucket")
    required_env.setenv("AWS_ACCESS_KEY_ID", "")
    required_env.setenv("AWS_SECRET_ACCESS_KEY", "  ")
    required_env.setenv("S3_ENDPOINT_URL", "")

    settings = Settings()

    assert settings.aws_access_key_id is None
    assert settings.aws_secret_access_key is None
    assert settings.s3_endpoint_url is None


def test_s3_secret_is_never_rendered() -> None:
    settings = Settings.model_validate(
        {**REQUIRED_S3, "aws_access_key_id": "id", "aws_secret_access_key": "s3-secret-value-xyz"}
    )

    assert "s3-secret-value-xyz" not in repr(settings)
    assert "s3-secret-value-xyz" not in str(settings.model_dump())


def test_bucket_is_required(required_env: pytest.MonkeyPatch) -> None:
    required_env.delenv("AWS_S3_BUCKET")

    with pytest.raises(ValidationError, match="aws_s3_bucket"):
        Settings()


def test_ml_settings_defaults_and_bounds() -> None:
    settings = _validate()

    assert settings.mlflow_tracking_uri is None  # ML disabled unless configured
    assert (settings.ml_max_rows, settings.ml_max_features, settings.ml_max_candidates) == (
        50_000, 50, 3,
    )  # fmt: skip
    assert (settings.ml_train_timeout_seconds, settings.ml_random_seed) == (120, 42)
    assert settings.ml_isolation == "process"
    assert _validate(mlflow_tracking_uri="  ").mlflow_tracking_uri is None
    for field, value in (
        ("ml_max_candidates", 4),
        ("ml_max_rows", 10),
        ("ml_train_timeout_seconds", 0),
        ("ml_isolation", "thread"),
        ("ml_random_seed", -1),
    ):
        with pytest.raises(ValidationError):
            _validate(**{field: value})
