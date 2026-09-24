"""User persistence.

Authorization rule for repositories: every query for a user-owned resource takes
the caller's ``owner_id`` and filters by it, so a resource belonging to someone
else is indistinguishable from a missing one (404). Users are the one exception:
they are the owners, looked up only by id (from a verified token) or by email
(at login).
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.user import User


class UserRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, user_id: uuid.UUID) -> User | None:
        return self._session.get(User, user_id)

    def get_by_email(self, email: str) -> User | None:
        return self._session.scalars(select(User).where(User.email == email)).one_or_none()

    def add(self, user: User) -> User:
        self._session.add(user)
        self._session.flush()
        return user
