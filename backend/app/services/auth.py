"""Registration, login and token-to-user resolution.

Logs identify users by id only (emails are personal data). Failure reasons are
logged for operators but never returned to clients.
"""

import logging
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, UnauthorizedError
from app.core.security import (
    AccessToken,
    InvalidTokenError,
    PasswordHasher,
    create_access_token,
    decode_access_token,
)
from app.db.models.user import User
from app.db.repositories.users import UserRepository

logger = logging.getLogger(__name__)


class EmailAlreadyRegisteredError(ConflictError):
    code = "EMAIL_ALREADY_REGISTERED"
    message = "An account with this email already exists."


class InvalidCredentialsError(UnauthorizedError):
    # Same response for unknown email and wrong password.
    code = "INVALID_CREDENTIALS"
    message = "Invalid email or password."


class InvalidAccessTokenError(UnauthorizedError):
    message = "Invalid or expired access token."


class InactiveUserError(ForbiddenError):
    code = "USER_INACTIVE"
    message = "This account is disabled."


def normalize_email(email: str) -> str:
    return email.strip().lower()


class AuthService:
    def __init__(self, session: Session, settings: Settings, hasher: PasswordHasher) -> None:
        self._session = session
        self._settings = settings
        self._hasher = hasher
        self._users = UserRepository(session)

    def register(self, email: str, password: str) -> User:
        email = normalize_email(email)
        if self._users.get_by_email(email) is not None:
            raise EmailAlreadyRegisteredError()

        user = User(email=email, hashed_password=self._hasher.hash(password))
        try:
            self._users.add(user)  # flushes: a unique violation can surface here...
            self._session.commit()  # ...or here
        except IntegrityError as exc:
            # Two concurrent registrations for the same email: the unique constraint wins.
            self._session.rollback()
            raise EmailAlreadyRegisteredError() from exc
        logger.info("user_registered", extra={"user_id": str(user.id)})
        return user

    def authenticate(self, email: str, password: str) -> User:
        user = self._users.get_by_email(normalize_email(email))
        if user is None:
            self._hasher.verify_dummy(password)  # equalise timing with the wrong-password path
            logger.info("login_failed", extra={"reason": "unknown_email"})
            raise InvalidCredentialsError()

        valid, upgraded_hash = self._hasher.verify(password, user.hashed_password)
        if not valid:
            logger.info("login_failed", extra={"reason": "wrong_password", "user_id": str(user.id)})
            raise InvalidCredentialsError()
        # Checked only after the password, so disabled accounts are not revealed to guessers.
        if not user.is_active:
            logger.info("login_failed", extra={"reason": "inactive", "user_id": str(user.id)})
            raise InactiveUserError()

        if upgraded_hash is not None:
            user.hashed_password = upgraded_hash
            self._session.commit()
            logger.info("password_hash_upgraded", extra={"user_id": str(user.id)})
        return user

    def login(self, email: str, password: str) -> AccessToken:
        user = self.authenticate(email, password)
        logger.info("login_succeeded", extra={"user_id": str(user.id)})
        return create_access_token(str(user.id), self._settings)

    def get_user_for_token(self, token: str) -> User:
        try:
            claims = decode_access_token(token, self._settings)
            user_id = uuid.UUID(claims.subject)
        except (InvalidTokenError, ValueError) as exc:
            logger.info("token_rejected", extra={"reason": str(exc) or type(exc).__name__})
            raise InvalidAccessTokenError() from exc

        user = self._users.get_by_id(user_id)
        if user is None:
            logger.info("token_rejected", extra={"reason": "unknown_subject"})
            raise InvalidAccessTokenError()
        if not user.is_active:
            raise InactiveUserError()
        return user
