"""Password hashing (Argon2id) and JWT access tokens.

Nothing in this module logs or returns secrets. Token validation errors are
collapsed into a single ``InvalidTokenError`` so callers cannot accidentally
tell clients *why* a token was rejected.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import jwt
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from app.core.config import Settings

ACCESS_TOKEN_TYPE = "access"  # noqa: S105 - token type label, not a secret
_REQUIRED_CLAIMS = ["sub", "exp", "iat", "nbf", "iss", "aud", "jti", "type"]


class PasswordHasher:
    """Argon2id hashing with argon2-cffi's defaults (RFC 9106 low-memory profile)."""

    def __init__(self) -> None:
        self._password_hash = PasswordHash((Argon2Hasher(),))
        # Verified against when the user does not exist, so an unknown email costs
        # the same time as a wrong password (prevents user enumeration by timing).
        self._dummy_hash = self._password_hash.hash(uuid.uuid4().hex)

    def hash(self, password: str) -> str:
        return self._password_hash.hash(password)

    def verify(self, password: str, hashed: str) -> tuple[bool, str | None]:
        """Return (is_valid, new_hash). new_hash is set when parameters have changed."""
        return self._password_hash.verify_and_update(password, hashed)

    def verify_dummy(self, password: str) -> None:
        self._password_hash.verify(password, self._dummy_hash)


@lru_cache
def get_password_hasher() -> PasswordHasher:
    return PasswordHasher()


class InvalidTokenError(Exception):
    """The token is malformed, forged, expired, or not an access token."""


@dataclass(frozen=True)
class AccessToken:
    token: str
    expires_in: int  # seconds


@dataclass(frozen=True)
class TokenClaims:
    subject: str
    token_id: str
    expires_at: datetime


def create_access_token(
    subject: str, settings: Settings, *, now: datetime | None = None
) -> AccessToken:
    issued_at = now or datetime.now(UTC)
    lifetime = timedelta(minutes=settings.jwt_access_token_expire_minutes)
    payload = {
        "sub": subject,
        "type": ACCESS_TOKEN_TYPE,
        "iat": issued_at,
        "nbf": issued_at,
        "exp": issued_at + lifetime,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "jti": uuid.uuid4().hex,  # unique id: enables revocation lists later
    }
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm
    )
    return AccessToken(token=token, expires_in=int(lifetime.total_seconds()))


def decode_access_token(token: str, settings: Settings) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],  # never trust the token's own "alg"
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": _REQUIRED_CLAIMS},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(type(exc).__name__) from exc

    if payload["type"] != ACCESS_TOKEN_TYPE:
        raise InvalidTokenError("WrongTokenType")
    if not isinstance(payload["sub"], str) or not isinstance(payload["jti"], str):
        raise InvalidTokenError("MalformedClaims")
    return TokenClaims(
        subject=payload["sub"],
        token_id=payload["jti"],
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
    )
