"""Supported upload formats and their canonical content types."""

from enum import StrEnum


class FileFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"


CANONICAL_CONTENT_TYPES: dict[FileFormat, str] = {
    FileFormat.CSV: "text/csv",
    FileFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

# Declared (client-supplied) MIME types we accept per format. The declaration is only a
# first filter: the file content is sniffed afterwards and is what actually decides.
# Browsers on Windows commonly send application/vnd.ms-excel for .csv files.
ACCEPTED_DECLARED_TYPES: dict[FileFormat, frozenset[str]] = {
    FileFormat.CSV: frozenset(
        {
            "text/csv",
            "application/csv",
            "text/x-csv",
            "application/x-csv",
            "text/comma-separated-values",
            "text/plain",
            "application/vnd.ms-excel",
            "application/octet-stream",
        }
    ),
    FileFormat.XLSX: frozenset(
        {
            CANONICAL_CONTENT_TYPES[FileFormat.XLSX],
            "application/zip",
            "application/x-zip-compressed",
            "application/octet-stream",
        }
    ),
}
