"""Authentication and authorization over HTTP, against the real test database."""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from app.core.config import Settings
from app.core.logging import ConsoleFormatter, JsonFormatter
from app.core.security import create_access_token
from app.db.database import Database
from app.db.models.user import User
from tests.conftest import make_settings

pytestmark = pytest.mark.integration

REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
EMAIL = "analyst@example.com"
PASSWORD = "correct-horse-battery-staple"


def _register(client: TestClient, email: str = EMAIL, password: str = PASSWORD) -> dict[str, str]:
    response = client.post(REGISTER, json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    body: dict[str, str] = response.json()
    return body


def _login(client: TestClient, email: str = EMAIL, password: str = PASSWORD) -> str:
    response = client.post(LOGIN, json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    token: str = response.json()["access_token"]
    return token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _error(response_json: dict[str, dict[str, object]]) -> dict[str, object]:
    return response_json["error"]


# --- registration ------------------------------------------------------------


def test_register_creates_user_and_never_returns_password(db_client: TestClient) -> None:
    response = db_client.post(REGISTER, json={"email": EMAIL, "password": PASSWORD})

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "email", "is_active", "created_at"}
    assert body["email"] == EMAIL
    assert body["is_active"] is True
    uuid.UUID(body["id"])
    assert PASSWORD not in response.text


def test_password_is_stored_as_argon2id_hash(db_client: TestClient, database: Database) -> None:
    user_id = _register(db_client)["id"]

    with database.session() as session:
        stored = session.get(User, uuid.UUID(user_id))
        assert stored is not None
        assert stored.hashed_password.startswith("$argon2id$")
        assert PASSWORD not in stored.hashed_password


def test_email_is_normalised_to_lower_case(db_client: TestClient) -> None:
    body = _register(db_client, email="  Analyst@Example.COM ")

    assert body["email"] == EMAIL
    assert _login(db_client, email="ANALYST@example.com")


def test_duplicate_email_is_rejected_case_insensitively(db_client: TestClient) -> None:
    _register(db_client)

    response = db_client.post(REGISTER, json={"email": EMAIL.upper(), "password": PASSWORD})

    assert response.status_code == 409
    assert _error(response.json())["code"] == "EMAIL_ALREADY_REGISTERED"


def test_database_enforces_lower_case_emails(database: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    with database.session() as session:
        session.add(User(email="Mixed@Example.com", hashed_password="hash-value-x"))
        with pytest.raises(IntegrityError, match="email_lowercase") as exc_info:
            session.commit()

    # SQLAlchemy hides bound parameters (hide_parameters=True)...
    assert "SQL parameters hidden" in str(exc_info.value)
    # ...and the row values PostgreSQL adds in its DETAIL line are scrubbed by the log
    # formatters, so they never reach a log line.
    exc = exc_info.value
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "db error", None, (type(exc), exc, exc.__traceback__)
    )
    for formatter in (JsonFormatter(), ConsoleFormatter()):
        formatted = formatter.format(record)
        assert "Mixed@Example.com" not in formatted
        assert "hash-value-x" not in formatted
        assert "email_lowercase" in formatted  # which constraint failed is still visible


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"email": "not-an-email", "password": PASSWORD}, "email"),
        ({"email": EMAIL, "password": "short-pw"}, "password"),
        ({"email": EMAIL, "password": " " * 20}, "password"),
        ({"email": EMAIL, "password": "x" * 129}, "password"),
        ({"email": EMAIL}, "password"),
    ],
)
def test_register_validation_errors(
    db_client: TestClient, payload: dict[str, str], field: str
) -> None:
    response = db_client.post(REGISTER, json=payload)

    assert response.status_code == 422
    error = _error(response.json())
    assert error["code"] == "VALIDATION_ERROR"
    details = error["details"]
    assert isinstance(details, list)
    assert details[0]["loc"] == ["body", field]
    if "password" in payload:
        assert payload["password"] not in response.text


def test_register_cannot_mass_assign_privileged_fields(db_client: TestClient) -> None:
    response = db_client.post(
        REGISTER, json={"email": EMAIL, "password": PASSWORD, "is_active": False}
    )

    assert response.status_code == 422
    assert _error(response.json())["code"] == "VALIDATION_ERROR"


# --- login -------------------------------------------------------------------


def test_login_returns_bearer_token(db_client: TestClient) -> None:
    _register(db_client)

    response = db_client.post(LOGIN, json={"email": EMAIL, "password": PASSWORD})

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 30 * 60
    assert body["access_token"].count(".") == 2


def test_wrong_password_and_unknown_email_are_indistinguishable(db_client: TestClient) -> None:
    _register(db_client)

    wrong_password = db_client.post(LOGIN, json={"email": EMAIL, "password": "wrong-password!"})
    unknown_email = db_client.post(
        LOGIN, json={"email": "nobody@example.com", "password": PASSWORD}
    )

    for response in (wrong_password, unknown_email):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    strip = [
        {k: v for k, v in _error(r.json()).items() if k != "request_id"}
        for r in (wrong_password, unknown_email)
    ]
    assert (
        strip[0]
        == strip[1]
        == {
            "code": "INVALID_CREDENTIALS",
            "message": "Invalid email or password.",
            "details": None,
        }
    )


def test_login_failures_are_logged_without_email_or_password(
    db_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    _register(db_client)

    with caplog.at_level(logging.INFO, logger="app.services.auth"):
        db_client.post(LOGIN, json={"email": EMAIL, "password": "wrong-password!"})

    reasons = [r.__dict__.get("reason") for r in caplog.records if r.getMessage() == "login_failed"]
    assert reasons == ["wrong_password"]
    service_log = "\n".join(
        f"{r.getMessage()} {r.__dict__}" for r in caplog.records if r.name.startswith("app.")
    )
    assert EMAIL not in service_log
    assert "wrong-password!" not in service_log


# --- current user / token validation ------------------------------------------


def test_me_returns_the_token_owner(db_client: TestClient) -> None:
    alice = _register(db_client, email="alice@example.com")
    bob = _register(db_client, email="bob@example.com")

    alice_me = db_client.get(ME, headers=_auth(_login(db_client, email="alice@example.com")))
    bob_me = db_client.get(ME, headers=_auth(_login(db_client, email="bob@example.com")))

    assert alice_me.status_code == bob_me.status_code == 200
    assert alice_me.json()["id"] == alice["id"]
    assert bob_me.json()["id"] == bob["id"]


def test_me_without_token_is_401_with_challenge(db_client: TestClient) -> None:
    response = db_client.get(ME)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert _error(response.json())["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize(
    "header",
    ["Bearer not-a-jwt", "Bearer ", "Basic dXNlcjpwYXNz", "bearer", "Token abc.def.ghi"],
)
def test_me_with_malformed_authorization_is_401(db_client: TestClient, header: str) -> None:
    response = db_client.get(ME, headers={"Authorization": header})

    assert response.status_code == 401
    assert _error(response.json())["code"] == "UNAUTHORIZED"


def test_expired_token_is_401(db_client: TestClient) -> None:
    user_id = _register(db_client)["id"]
    expired = create_access_token(
        user_id, make_settings(), now=datetime.now(UTC) - timedelta(hours=1)
    )

    response = db_client.get(ME, headers=_auth(expired.token))

    assert response.status_code == 401
    assert _error(response.json())["message"] == "Invalid or expired access token."


def test_token_signed_with_another_secret_is_401(db_client: TestClient) -> None:
    user_id = _register(db_client)["id"]
    forged = create_access_token(
        user_id, make_settings(jwt_secret="attacker-controlled-secret-0123456789abcdef")
    )

    assert db_client.get(ME, headers=_auth(forged.token)).status_code == 401


def test_token_for_deleted_user_is_401(db_client: TestClient, database: Database) -> None:
    _register(db_client)
    token = _login(db_client)
    with database.session() as session:
        session.execute(text("DELETE FROM users"))
        session.commit()

    assert db_client.get(ME, headers=_auth(token)).status_code == 401


def test_token_with_non_uuid_subject_is_401(db_client: TestClient) -> None:
    token = create_access_token("not-a-uuid", make_settings()).token

    assert db_client.get(ME, headers=_auth(token)).status_code == 401


def test_inactive_user_is_forbidden(db_client: TestClient, database: Database) -> None:
    _register(db_client)
    token = _login(db_client)
    with database.session() as session:
        session.execute(update(User).where(User.email == EMAIL).values(is_active=False))
        session.commit()

    me = db_client.get(ME, headers=_auth(token))
    login = db_client.post(LOGIN, json={"email": EMAIL, "password": PASSWORD})
    login_wrong_password = db_client.post(LOGIN, json={"email": EMAIL, "password": "nope-nope-1"})

    assert me.status_code == 403
    assert _error(me.json())["code"] == "USER_INACTIVE"
    assert login.status_code == 403
    # Without the right password, a disabled account looks like any failed login.
    assert login_wrong_password.status_code == 401


def test_outdated_password_hash_is_upgraded_on_login(
    db_client: TestClient, database: Database
) -> None:
    from pwdlib.hashers.argon2 import Argon2Hasher

    _register(db_client)
    weak_hash = Argon2Hasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    with database.session() as session:
        session.execute(update(User).values(hashed_password=weak_hash))
        session.commit()

    _login(db_client)

    with database.session() as session:
        stored = session.scalars(select(User.hashed_password)).one()
    assert stored != weak_hash
    assert stored.startswith("$argon2id$")
    assert _login(db_client)  # the upgraded hash still verifies


def test_authenticated_requests_are_access_logged_with_user_id(
    db_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    user_id = _register(db_client)["id"]
    token = _login(db_client)

    with caplog.at_level(logging.INFO, logger="app.request"):
        db_client.get(ME, headers=_auth(token))

    completed = [r for r in caplog.records if r.getMessage() == "request_completed"]
    assert completed[-1].__dict__["user_id"] == user_id
    assert token not in caplog.text


def test_openapi_documents_bearer_auth(db_client: TestClient) -> None:
    schema = db_client.get("/openapi.json").json()

    assert schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    assert {"/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/me"} <= set(
        schema["paths"]
    )
    assert schema["paths"]["/api/v1/auth/me"]["get"]["security"] == [{"HTTPBearer": []}]


def test_concurrent_duplicate_registration_is_a_conflict_not_a_500(
    database: Database, db_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests pass the "email exists?" check at once; the unique constraint decides."""
    from app.core.security import get_password_hasher
    from app.db.repositories.users import UserRepository
    from app.services.auth import AuthService, EmailAlreadyRegisteredError

    with database.session() as session:
        AuthService(session, db_settings, get_password_hasher()).register(EMAIL, PASSWORD)

    # Simulate the race: the second request's pre-check sees no user yet.
    monkeypatch.setattr(UserRepository, "get_by_email", lambda self, email: None)
    with database.session() as session:
        service = AuthService(session, db_settings, get_password_hasher())
        with pytest.raises(EmailAlreadyRegisteredError):
            service.register(EMAIL, PASSWORD)

    with database.session() as session:
        assert session.scalars(select(User)).all()[0].email == EMAIL
        assert len(session.scalars(select(User)).all()) == 1
