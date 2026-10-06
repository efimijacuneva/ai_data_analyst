"""Request context middleware: request IDs, access logging, last-resort error handling.

Implemented as a pure ASGI middleware (not BaseHTTPMiddleware) so it does not
buffer responses and works unchanged for streaming responses such as downloads.
"""

import contextlib
import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import error_response
from app.core.logging import request_id_var

logger = logging.getLogger("app.request")

REQUEST_ID_HEADER = "X-Request-ID"
# Accept caller-provided IDs only if they are short and log-safe (no injection of
# newlines or control characters into log lines).
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(incoming: str | None) -> str:
    if incoming and _VALID_REQUEST_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(Headers(scope=scope).get(REQUEST_ID_HEADER))
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            # Full traceback goes to the logs; the client gets a generic error.
            logger.exception("unhandled_exception")
            if response_started:
                raise
            response = error_response(500, "INTERNAL_ERROR", "An unexpected error occurred.")
            await response(scope, receive, send_with_request_id)
        finally:
            # Path only: query strings may carry tokens or other sensitive values.
            extra = {
                "method": scope.get("method"),
                "path": scope.get("path"),
                "status_code": status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            # Set by the auth dependency via request.state (backed by scope["state"]).
            user_id = scope.get("state", {}).get("user_id")
            if user_id:
                extra["user_id"] = user_id
            logger.info("request_completed", extra=extra)
            request_id_var.reset(token)


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject request bodies above a limit without buffering them.

    A declared Content-Length over the limit is refused before any byte is read.
    Chunked bodies are counted as they stream and cut off at the limit. FastAPI
    turns errors raised while parsing a body into a 400, so once the limit is hit
    this middleware suppresses whatever the app sends and answers 413 itself.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_limit: int,
        path_limits: dict[str, int] | None = None,
        path_error_codes: dict[str, str] | None = None,
    ) -> None:
        self.app = app
        self.default_limit = default_limit
        self.path_limits = path_limits or {}
        self.path_error_codes = path_error_codes or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = self.path_limits.get(path, self.default_limit)
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send, path, limit)
            return

        received = 0
        exceeded = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLargeError
            return message

        async def guarded_send(message: Message) -> None:
            if not exceeded:
                await send(message)

        with contextlib.suppress(_BodyTooLargeError):
            await self.app(scope, limited_receive, guarded_send)
        if exceeded:
            await self._reject(scope, receive, send, path, limit)

    async def _reject(
        self, scope: Scope, receive: Receive, send: Send, path: str, limit: int
    ) -> None:
        logger.info("request_body_too_large", extra={"path": path, "limit_bytes": limit})
        code = self.path_error_codes.get(path, "PAYLOAD_TOO_LARGE")
        response = error_response(
            413, code, f"The request body exceeds the limit of {_format_bytes(limit)}."
        )
        await response(scope, receive, send)


def _format_bytes(size: int) -> str:
    return f"{size / (1024 * 1024):.0f} MB" if size >= 1024 * 1024 else f"{size} bytes"


class SecurityHeadersMiddleware:
    """Headers every API response needs, including error responses.

    * ``X-Content-Type-Options: nosniff`` on everything;
    * ``Cache-Control: no-store`` (and ``Pragma: no-cache``) on ``/api/`` responses: they
      carry private data and, for login, a bearer token, which must never be stored by a
      browser or an intermediate cache (RFC 6749 section 5.1). A route that sets its own
      Cache-Control keeps it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        private = scope.get("path", "").startswith("/api/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                if private and "cache-control" not in headers:
                    headers["Cache-Control"] = "no-store"
                    headers["Pragma"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_with_headers)
