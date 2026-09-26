"""Password hashing and JWT validation, including forged and malformed tokens."""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import Settings
from app.core.security import (
    InvalidTokenError,
    PasswordHasher,
    create_access_token,
    decode_access_token,
)
from tests.conftest import TEST_JWT_SECRET, make_settings

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture(scope="module")
def hasher() -> PasswordHasher:
    return PasswordHasher()


def _claims(settings: Settings, **overrides: object) -> dict[str, object]:
    now = datetime.now(UTC)
    claims: dict[str, object] = {
        "sub": str(uuid.uuid4()),
        "type": "access",
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=5),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "jti": uuid.uuid4().hex,
    }
    claims.update(overrides)
    return claims


def _sign(claims: dict[str, object], secret: str = TEST_JWT_SECRET) -> str:
    return jwt.encode(claims, secret, algorithm="HS256")


# --- passwords -------------------------------------------------------------


def test_hash_is_argon2id_and_never_contains_the_password(hasher: PasswordHasher) -> None:
    hashed = hasher.hash(PASSWORD)

    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed


def test_same_password_hashes_differently_each_time(hasher: PasswordHasher) -> None:
    assert hasher.hash(PASSWORD) != hasher.hash(PASSWORD)  # random salt


def test_verify_accepts_correct_and_rejects_wrong_password(hasher: PasswordHasher) -> None:
    hashed = hasher.hash(PASSWORD)

    assert hasher.verify(PASSWORD, hashed) == (True, None)
    assert hasher.verify("wrong-password-123", hashed)[0] is False


def test_verify_signals_rehash_for_outdated_parameters(hasher: PasswordHasher) -> None:
    from pwdlib.hashers.argon2 import Argon2Hasher

    weak_hash = Argon2Hasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)

    valid, upgraded = hasher.verify(PASSWORD, weak_hash)

    assert valid is True
    assert upgraded is not None
    assert upgraded != weak_hash
    assert hasher.verify(PASSWORD, upgraded) == (True, None)


# --- tokens ----------------------------------------------------------------


def test_token_roundtrip() -> None:
    settings = make_settings()
    subject = str(uuid.uuid4())

    token = create_access_token(subject, settings)
    claims = decode_access_token(token.token, settings)

    assert claims.subject == subject
    assert token.expires_in == settings.jwt_access_token_expire_minutes * 60
    assert claims.expires_at > datetime.now(UTC)


def test_token_ids_are_unique() -> None:
    settings = make_settings()

    first = decode_access_token(create_access_token("u", settings).token, settings)
    second = decode_access_token(create_access_token("u", settings).token, settings)

    assert first.token_id != second.token_id


def test_expired_token_is_rejected() -> None:
    settings = make_settings()
    issued = datetime.now(UTC) - timedelta(hours=2)
    token = create_access_token("user", settings, now=issued).token

    with pytest.raises(InvalidTokenError, match="ExpiredSignatureError"):
        decode_access_token(token, settings)


def test_token_signed_with_another_secret_is_rejected() -> None:
    settings = make_settings()
    token = _sign(_claims(settings), secret="another-secret-that-is-long-enough-000000")

    with pytest.raises(InvalidTokenError, match="InvalidSignatureError"):
        decode_access_token(token, settings)


def test_tampered_payload_is_rejected() -> None:
    settings = make_settings()
    header, payload, signature = create_access_token("user-a", settings).token.split(".")
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=="))
    decoded["sub"] = "user-b"
    forged_payload = base64.urlsafe_b64encode(json.dumps(decoded).encode()).rstrip(b"=").decode()

    with pytest.raises(InvalidTokenError):
        decode_access_token(f"{header}.{forged_payload}.{signature}", settings)


def test_unsigned_alg_none_token_is_rejected() -> None:
    settings = make_settings()
    token = jwt.encode(_claims(settings), key="", algorithm="none")  # "" = no key

    with pytest.raises(InvalidTokenError):
        decode_access_token(token, settings)


def test_token_with_other_hmac_algorithm_is_rejected() -> None:
    # Same secret, different algorithm. The secret is long enough for HS512 (64+ bytes)
    # so the forgery itself is well-formed and only the algorithm pin can reject it.
    secret = "s" * 64
    settings = make_settings(jwt_secret=secret)
    token = jwt.encode(_claims(settings), secret, algorithm="HS512")

    with pytest.raises(InvalidTokenError, match="InvalidAlgorithmError"):
        decode_access_token(token, settings)


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"aud": "some-other-service"}, "InvalidAudienceError"),
        ({"iss": "someone-else"}, "InvalidIssuerError"),
        ({"type": "refresh"}, "WrongTokenType"),
        ({"nbf": datetime.now(UTC) + timedelta(hours=1)}, "ImmatureSignatureError"),
    ],
)
def test_token_with_wrong_claims_is_rejected(override: dict[str, object], error: str) -> None:
    settings = make_settings()

    with pytest.raises(InvalidTokenError, match=error):
        decode_access_token(_sign(_claims(settings, **override)), settings)


@pytest.mark.parametrize("missing", ["sub", "exp", "iat", "nbf", "iss", "aud", "jti", "type"])
def test_token_missing_required_claim_is_rejected(missing: str) -> None:
    settings = make_settings()
    claims = _claims(settings)
    del claims[missing]

    with pytest.raises(InvalidTokenError):
        decode_access_token(_sign(claims), settings)


@pytest.mark.parametrize("garbage", ["", "not-a-jwt", "a.b.c", "Bearer x.y.z"])
def test_malformed_tokens_are_rejected(garbage: str) -> None:
    with pytest.raises(InvalidTokenError):
        decode_access_token(garbage, make_settings())
