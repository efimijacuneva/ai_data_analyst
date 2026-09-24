"""Object storage contract.

Every implementation validates keys itself (defence in depth): even if a caller
built a key from untrusted input by mistake, nothing can be written outside the
application's key namespace.
"""

import re
from pathlib import Path
from typing import Protocol

from app.core.errors import ServiceUnavailableError

# Keys are relative, slash-separated paths made of safe segments. No "..", no
# leading slash, no backslashes, no control characters, no empty segments.
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_KEY_LENGTH = 512


class InvalidObjectKeyError(ValueError):
    """Raised for keys that could escape or pollute the storage namespace."""


class StorageUnavailableError(ServiceUnavailableError):
    code = "STORAGE_UNAVAILABLE"
    message = "File storage is temporarily unavailable."


class ObjectNotFoundError(Exception):
    """The requested object does not exist."""


def validate_object_key(key: str, *, prefix: bool = False) -> str:
    """Return ``key`` if it is safe; raise ``InvalidObjectKeyError`` otherwise.

    With ``prefix=True`` a single trailing slash is allowed (for prefix listings).
    """
    body = key[:-1] if prefix and key.endswith("/") else key
    if not body or len(key) > MAX_KEY_LENGTH:
        raise InvalidObjectKeyError("Object key is empty or too long")
    segments = body.split("/")
    if any(not _SEGMENT.fullmatch(segment) for segment in segments):
        raise InvalidObjectKeyError("Object key contains an unsafe segment")
    return key


class ObjectStorage(Protocol):
    """Minimal object-store API used by the application (local emulator and AWS S3)."""

    def put_file(self, key: str, path: Path, *, content_type: str) -> None: ...

    def download_file(self, key: str, path: Path) -> None: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...

    def delete_prefix(self, prefix: str) -> int:
        """Delete every object under ``prefix`` (must end with "/"); return the count."""
        ...

    def check(self) -> None:
        """Raise ``StorageUnavailableError`` if the bucket is unreachable."""
        ...
