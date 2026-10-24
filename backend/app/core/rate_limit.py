"""Rate limits for abuse protection: request budgets and failed-login limits.

Each limit is a fixed window over a subject (a user id, a client address, an account).
Subjects are hashed before they become counter keys, so no email address or IP address
is stored in Redis. While Redis is unreachable the API counts in its own process instead
(``app.core.counters.for_rate_limits``): the limits still hold, per process, and a request
waits for Redis 0.25 s at most. Only a store with no such fallback makes the limiter fail
**open** (logs ``rate_limit_unavailable`` and lets the request through): an outage of an
abuse-protection aid must not take the API down. The per-user LLM limit, which protects
money rather than availability, fails closed instead (app/llm/usage.py).
"""

import hashlib
import logging
from dataclasses import dataclass
from http import HTTPStatus
from ipaddress import IPv4Network, IPv6Network, ip_address

from app.core.config import Settings
from app.core.counters import CounterStore, CounterStoreError
from app.core.errors import AppError

logger = logging.getLogger(__name__)

MINUTE = 60
HOUR = 3600


class RateLimitedError(AppError):
    status_code = HTTPStatus.TOO_MANY_REQUESTS
    code = "RATE_LIMITED"
    message = "Too many requests. Try again later."

    def __init__(
        self, retry_after: int, *, code: str | None = None, message: str | None = None
    ) -> None:
        retry_after = max(1, retry_after)
        super().__init__(message, code=code, details={"retry_after_seconds": retry_after})
        self.headers = {"Retry-After": str(retry_after)}


class TooManyLoginAttemptsError(RateLimitedError):
    code = "TOO_MANY_LOGIN_ATTEMPTS"
    # The same answer whichever limit was hit, and whether or not the account exists.
    message = "Too many failed login attempts. Try again later."


@dataclass(frozen=True)
class Limit:
    name: str  # part of the counter key, e.g. "upload"
    max_count: int  # 0 = disabled
    window_seconds: int


def _key(limit: Limit, subject: str) -> str:
    digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:32]
    return f"rl:{limit.name}:{digest}"


class RateLimiter:
    def __init__(self, store: CounterStore, *, enabled: bool = True) -> None:
        self._store = store
        self._enabled = enabled

    def _active(self, limit: Limit) -> bool:
        return self._enabled and limit.max_count > 0

    def hit(self, limit: Limit, subject: str) -> None:
        """Count one request against ``limit``; raise RateLimitedError once it is exceeded."""
        if not self._active(limit):
            return
        key = _key(limit, subject)
        try:
            count = self._store.increment(key, limit.window_seconds)
            if count <= limit.max_count:
                return
            _, retry_after = self._store.get(key)
        except CounterStoreError as exc:
            self._unavailable(limit, exc)
            return
        logger.info("rate_limited", extra={"limit": limit.name})
        raise RateLimitedError(retry_after or limit.window_seconds)

    def blocked_for(self, limit: Limit, subject: str) -> int:
        """Seconds until ``subject`` may try again (0 = not blocked); counts nothing."""
        if not self._active(limit):
            return 0
        try:
            count, retry_after = self._store.get(_key(limit, subject))
        except CounterStoreError as exc:
            self._unavailable(limit, exc)
            return 0
        return (retry_after or limit.window_seconds) if count >= limit.max_count else 0

    def record(self, limit: Limit, subject: str) -> None:
        """Count one event (e.g. a failed login) without enforcing the limit now."""
        if not self._active(limit):
            return
        try:
            self._store.increment(_key(limit, subject), limit.window_seconds)
        except CounterStoreError as exc:
            self._unavailable(limit, exc)

    def reset(self, limit: Limit, subject: str) -> None:
        if not self._active(limit):
            return
        try:
            self._store.reset(_key(limit, subject))
        except CounterStoreError as exc:
            self._unavailable(limit, exc)

    @staticmethod
    def _unavailable(limit: Limit, exc: CounterStoreError) -> None:
        logger.warning(
            "rate_limit_unavailable", extra={"limit": limit.name, "error_type": str(exc)}
        )


def client_address(
    peer: str | None,
    forwarded_for: str | None,
    trusted_proxies: list[IPv4Network | IPv6Network],
) -> str:
    """The client's address for rate limiting.

    X-Forwarded-For is honoured only when the direct peer is a trusted proxy (a client can
    write anything into that header). nginx *appends* the address it saw, so the answer is
    the right-most entry that is not itself a trusted proxy; anything unparsable stops the
    walk and the last trusted hop's view (the peer) is used.
    """
    peer = peer or "unknown"
    if not forwarded_for or not _is_trusted(peer, trusted_proxies):
        return peer
    for entry in reversed([part.strip() for part in forwarded_for.split(",")]):
        if not _is_ip(entry):
            return peer
        if not _is_trusted(entry, trusted_proxies):
            return entry
    return peer


def _is_ip(value: str) -> bool:
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def _is_trusted(address: str, networks: list[IPv4Network | IPv6Network]) -> bool:
    if not networks or not _is_ip(address):
        return False
    parsed = ip_address(address)
    return any(parsed in network for network in networks)


class LoginThrottle:
    """Failed-login limits, checked *before* the password is verified.

    Three counters of failures in one window (LOGIN_FAILURE_WINDOW_SECONDS):
    per account and client address (stops one guesser quickly without locking the owner
    out from elsewhere), per account (caps guessing spread over many addresses), and per
    client address (caps one source trying many accounts). A blocked attempt costs no
    password hash and reveals nothing: the answer is the same for every limit and for
    unknown accounts. A successful login clears the account-and-address counter only.
    """

    def __init__(self, limiter: RateLimiter, settings: Settings) -> None:
        window = settings.login_failure_window_seconds
        self._limiter = limiter
        self._account_ip = Limit(
            "login-account-ip", settings.login_max_failures_per_account_ip, window
        )
        self._account = Limit("login-account", settings.login_max_failures_per_account, window)
        self._ip = Limit("login-ip", settings.login_max_failures_per_ip, window)

    def _subjects(self, email: str, address: str) -> list[tuple[Limit, str]]:
        return [
            (self._account_ip, f"{email}|{address}"),
            (self._account, email),
            (self._ip, address),
        ]

    def check(self, email: str, address: str) -> None:
        retry_after = max(
            self._limiter.blocked_for(limit, subject)
            for limit, subject in self._subjects(email, address)
        )
        if retry_after:
            logger.info("login_throttled")
            raise TooManyLoginAttemptsError(retry_after)

    def failed(self, email: str, address: str) -> None:
        for limit, subject in self._subjects(email, address):
            self._limiter.record(limit, subject)

    def succeeded(self, email: str, address: str) -> None:
        self._limiter.reset(self._account_ip, f"{email}|{address}")
