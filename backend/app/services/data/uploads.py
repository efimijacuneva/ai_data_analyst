"""Receiving an upload safely: filename sanitising, format detection, bounded
spooling to disk with hashing, and content sniffing.

Nothing here trusts the client: the filename is display-only, the declared MIME
type is only a first filter, and the bytes are inspected before any parser runs.
"""

import codecs
import hashlib
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from app.services.data.errors import (
    EmptyDatasetError,
    FileTooLargeError,
    MalformedDatasetError,
    UnsupportedFileTypeError,
)
from app.services.data.formats import ACCEPTED_DECLARED_TYPES, CANONICAL_CONTENT_TYPES, FileFormat

CHUNK_SIZE = 1024 * 1024
MAX_FILENAME_LENGTH = 255
DEFAULT_FILENAME = "upload"

# Zip-bomb guards for .xlsx packages. Declared sizes bound what zipfile will
# actually decompress, so checking them up front is sufficient.
MAX_XLSX_ENTRIES = 10_000
MAX_XLSX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 250
_RATIO_CHECK_MIN_BYTES = 1024 * 1024

_ZIP_MAGIC = b"PK\x03\x04"
_BINARY_SIGNATURES: dict[bytes, str] = {
    b"\xd0\xcf\x11\xe0": "Legacy .xls files are not supported; save the workbook as .xlsx.",
    b"%PDF": "PDF files are not supported.",
    b"\x89PNG": "Image files are not supported.",
    b"\xff\xd8\xff": "Image files are not supported.",
    b"GIF8": "Image files are not supported.",
    b"\x1f\x8b": "Compressed files are not supported.",
    b"MZ": "Executable files are not supported.",
    b"\x7fELF": "Executable files are not supported.",
}
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class ReceivedUpload:
    path: Path
    size_bytes: int
    sha256: str
    display_name: str
    file_format: FileFormat

    @property
    def content_type(self) -> str:
        return CANONICAL_CONTENT_TYPES[self.file_format]


def sanitize_filename(raw: str | None) -> str:
    """Display-only name: last path component, normalised, no control characters.

    The result is never used to build a filesystem path or an object key.
    """
    if not raw:
        return DEFAULT_FILENAME
    name = unicodedata.normalize("NFKC", raw)
    name = PurePosixPath(name.replace("\\", "/")).name  # drop any directory part
    name = _CONTROL_CHARS.sub("", "".join(c for c in name if unicodedata.category(c) != "Cf"))
    name = name.strip().lstrip(".").strip()
    if len(name) > MAX_FILENAME_LENGTH:
        suffix = PurePosixPath(name).suffix[:16]
        name = name[: MAX_FILENAME_LENGTH - len(suffix)] + suffix
    return name or DEFAULT_FILENAME


def detect_format(display_name: str) -> FileFormat:
    suffix = PurePosixPath(display_name).suffix.lower().lstrip(".")
    try:
        return FileFormat(suffix)
    except ValueError:
        raise UnsupportedFileTypeError() from None


def check_declared_content_type(file_format: FileFormat, declared: str | None) -> None:
    if not declared:
        return
    media_type = declared.split(";", 1)[0].strip().lower()
    if media_type not in ACCEPTED_DECLARED_TYPES[file_format]:
        raise UnsupportedFileTypeError(
            f"The declared content type does not match a .{file_format.value} file."
        )


def spool_to_file(source: BinaryIO, destination: Path, *, max_bytes: int) -> tuple[int, str]:
    """Copy ``source`` to ``destination`` in chunks, enforcing ``max_bytes``.

    Memory use is one chunk regardless of file size. Returns (size, sha256 hex).
    """
    digest = hashlib.sha256()
    size = 0
    with destination.open("wb") as out:
        while chunk := source.read(CHUNK_SIZE):
            size += len(chunk)
            if size > max_bytes:
                raise FileTooLargeError(
                    f"The file exceeds the maximum upload size of {max_bytes // (1024 * 1024)} MB."
                )
            digest.update(chunk)
            out.write(chunk)
    if size == 0:
        raise EmptyDatasetError("The file is empty.")
    return size, digest.hexdigest()


def verify_content(path: Path, file_format: FileFormat) -> None:
    """Check that the bytes really are what the extension claims."""
    with path.open("rb") as handle:
        head = handle.read(8)
    if file_format is FileFormat.XLSX:
        _verify_xlsx_package(path, head)
    else:
        _verify_csv_text(path, head)


def _verify_csv_text(path: Path, head: bytes) -> None:
    if head.startswith(_ZIP_MAGIC):
        raise UnsupportedFileTypeError(
            "This file is a ZIP/Excel package; upload Excel workbooks with the .xlsx extension."
        )
    for signature, message in _BINARY_SIGNATURES.items():
        if head.startswith(signature):
            raise UnsupportedFileTypeError(message)
    if head.startswith(_UTF16_BOMS):
        raise MalformedDatasetError("CSV files must be UTF-8 encoded.")

    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    has_content = False
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            if b"\x00" in chunk:
                raise UnsupportedFileTypeError("The file contains binary data, not CSV text.")
            try:
                text = decoder.decode(chunk)
            except UnicodeDecodeError:
                raise MalformedDatasetError("CSV files must be UTF-8 encoded.") from None
            has_content = has_content or bool(text.strip().lstrip("﻿"))
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            raise MalformedDatasetError("CSV files must be UTF-8 encoded.") from None
    if not has_content:
        raise EmptyDatasetError("The file is empty.")


def _verify_xlsx_package(path: Path, head: bytes) -> None:
    if not head.startswith(_ZIP_MAGIC):
        raise UnsupportedFileTypeError("The file is not a valid .xlsx workbook.")
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile:
        raise MalformedDatasetError("The .xlsx file is corrupted.") from None

    names = {entry.filename for entry in entries}
    if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
        raise UnsupportedFileTypeError("The file is not a valid .xlsx workbook.")
    if "xl/vbaProject.bin" in names:
        raise UnsupportedFileTypeError("Macro-enabled workbooks are not supported.")
    if any(entry.flag_bits & 0x1 for entry in entries):
        raise UnsupportedFileTypeError("Password-protected workbooks are not supported.")
    if len(entries) > MAX_XLSX_ENTRIES:
        raise MalformedDatasetError("The .xlsx package contains too many parts.")

    total = 0
    for entry in entries:
        total += entry.file_size
        ratio = entry.file_size / max(entry.compress_size, 1)
        if entry.file_size > _RATIO_CHECK_MIN_BYTES and ratio > MAX_XLSX_COMPRESSION_RATIO:
            raise MalformedDatasetError("The .xlsx package is suspiciously compressed.")
    if total > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise MalformedDatasetError("The .xlsx package is too large when uncompressed.")


def receive_upload(
    source: BinaryIO,
    *,
    filename: str | None,
    declared_content_type: str | None,
    workdir: Path,
    max_bytes: int,
) -> ReceivedUpload:
    """Validate metadata, spool the bytes to ``workdir`` and verify the content."""
    display_name = sanitize_filename(filename)
    file_format = detect_format(display_name)
    check_declared_content_type(file_format, declared_content_type)

    # Fixed server-side name: the client's filename never touches the filesystem.
    path = workdir / f"upload.{file_format.value}"
    size, sha256 = spool_to_file(source, path, max_bytes=max_bytes)
    verify_content(path, file_format)
    return ReceivedUpload(
        path=path,
        size_bytes=size,
        sha256=sha256,
        display_name=display_name,
        file_format=file_format,
    )
