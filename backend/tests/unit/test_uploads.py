"""Upload reception: filenames, formats, size limits and content sniffing."""

import io
import zipfile
from pathlib import Path

import pytest

from app.services.data.errors import (
    EmptyDatasetError,
    FileTooLargeError,
    MalformedDatasetError,
    UnsupportedFileTypeError,
)
from app.services.data.formats import FileFormat
from app.services.data.uploads import (
    check_declared_content_type,
    detect_format,
    receive_upload,
    sanitize_filename,
    spool_to_file,
    verify_content,
)
from tests.factories import SALES_CSV, XLSX_TYPE, xlsx_bytes, zip_bytes

# --- filenames -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sales.csv", "sales.csv"),
        ("../../etc/passwd.csv", "passwd.csv"),
        ("C:\\Users\\victim\\Desktop\\data.CSV", "data.CSV"),
        ("/var/www/../../x.xlsx", "x.xlsx"),
        ("re\x00po\x1frt\x7f.csv", "report.csv"),
        ("  ..hidden.csv  ", "hidden.csv"),
        ("evil\u202ecod.csv", "evilcod.csv"),  # right-to-left override removed
        ("", "upload"),
        (None, "upload"),
        ("../..", "upload"),
    ],
)
def test_sanitize_filename_keeps_only_a_safe_display_name(raw: str | None, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_truncates_but_keeps_extension() -> None:
    name = sanitize_filename("a" * 400 + ".csv")

    assert len(name) == 255
    assert name.endswith(".csv")


@pytest.mark.parametrize(
    ("name", "expected"),
    [("data.csv", FileFormat.CSV), ("DATA.CSV", FileFormat.CSV), ("book.xlsx", FileFormat.XLSX)],
)
def test_detect_format(name: str, expected: FileFormat) -> None:
    assert detect_format(name) is expected


@pytest.mark.parametrize(
    "name", ["data.xls", "data.xlsm", "data.txt", "data.csv.exe", "data", ".csv", "data.parquet"]
)
def test_unsupported_extensions_are_rejected(name: str) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        detect_format(name)


# --- declared content types --------------------------------------------------------


@pytest.mark.parametrize(
    ("file_format", "declared"),
    [
        (FileFormat.CSV, "text/csv"),
        (FileFormat.CSV, "text/csv; charset=utf-8"),
        (FileFormat.CSV, "application/vnd.ms-excel"),  # what Windows browsers send for .csv
        (FileFormat.CSV, None),
        (FileFormat.XLSX, XLSX_TYPE),
        (FileFormat.XLSX, "application/octet-stream"),
    ],
)
def test_plausible_declared_types_are_accepted(file_format: FileFormat, declared: str) -> None:
    check_declared_content_type(file_format, declared)


@pytest.mark.parametrize(
    ("file_format", "declared"),
    [
        (FileFormat.CSV, "image/png"),
        (FileFormat.CSV, "application/x-msdownload"),
        (FileFormat.XLSX, "text/csv"),
        (FileFormat.XLSX, "text/html"),
    ],
)
def test_mismatched_declared_types_are_rejected(file_format: FileFormat, declared: str) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        check_declared_content_type(file_format, declared)


# --- spooling ------------------------------------------------------------------------


def test_spool_hashes_and_counts(tmp_path: Path) -> None:
    import hashlib

    data = SALES_CSV.encode()
    size, digest = spool_to_file(io.BytesIO(data), tmp_path / "f", max_bytes=10_000)

    assert size == len(data)
    assert digest == hashlib.sha256(data).hexdigest()
    assert (tmp_path / "f").read_bytes() == data


def test_spool_enforces_size_limit(tmp_path: Path) -> None:
    with pytest.raises(FileTooLargeError):
        spool_to_file(io.BytesIO(b"x" * 101), tmp_path / "f", max_bytes=100)


def test_spool_rejects_empty_files(tmp_path: Path) -> None:
    with pytest.raises(EmptyDatasetError):
        spool_to_file(io.BytesIO(b""), tmp_path / "f", max_bytes=100)


# --- CSV sniffing -------------------------------------------------------------------


def _write(tmp_path: Path, data: bytes, name: str = "upload.bin") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_valid_utf8_csv_passes(tmp_path: Path) -> None:
    verify_content(_write(tmp_path, "name,city\nZoë,Skopje\n".encode()), FileFormat.CSV)


def test_utf8_bom_is_accepted(tmp_path: Path) -> None:
    verify_content(_write(tmp_path, b"\xef\xbb\xbfa,b\n1,2\n"), FileFormat.CSV)


@pytest.mark.parametrize(
    "data",
    [
        b"PK\x03\x04rest-of-zip",
        b"\xd0\xcf\x11\xe0legacy-xls",
        b"%PDF-1.7",
        b"\x89PNG\r\n",
        b"MZ\x90\x00",
        b"a,b\n1,\x002\n",
    ],
)
def test_binary_content_is_not_accepted_as_csv(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        verify_content(_write(tmp_path, data), FileFormat.CSV)


@pytest.mark.parametrize(
    "data",
    [
        "name\nZoë\n".encode("latin-1"),
        "a,b\n1,2\n".encode("utf-16"),
        b"a,b\n1,\xe2\x82",  # truncated multi-byte sequence at end of file
    ],
)
def test_non_utf8_csv_is_malformed(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(MalformedDatasetError, match="UTF-8"):
        verify_content(_write(tmp_path, data), FileFormat.CSV)


def test_whitespace_only_csv_is_empty(tmp_path: Path) -> None:
    with pytest.raises(EmptyDatasetError):
        verify_content(_write(tmp_path, b" \n\n\t\n"), FileFormat.CSV)


def test_multibyte_character_split_across_chunks_is_fine(tmp_path: Path) -> None:
    from app.services.data.uploads import CHUNK_SIZE

    # "é" is two bytes; place it so the chunk boundary falls between them.
    data = b"a\n" + b"x" * (CHUNK_SIZE - 3) + "é\n".encode()
    verify_content(_write(tmp_path, data), FileFormat.CSV)


# --- XLSX package checks -----------------------------------------------------------


def test_valid_xlsx_passes(tmp_path: Path) -> None:
    verify_content(_write(tmp_path, xlsx_bytes([["a"], [1]])), FileFormat.XLSX)


def test_xlsx_must_be_a_zip(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        verify_content(_write(tmp_path, SALES_CSV.encode()), FileFormat.XLSX)


def test_corrupted_zip_is_malformed(tmp_path: Path) -> None:
    with pytest.raises(MalformedDatasetError):
        verify_content(_write(tmp_path, b"PK\x03\x04" + b"\x00" * 64), FileFormat.XLSX)


def test_zip_that_is_not_a_workbook_is_rejected(tmp_path: Path) -> None:
    data = zip_bytes({"readme.txt": b"hello"})

    with pytest.raises(UnsupportedFileTypeError, match=r"not a valid \.xlsx"):
        verify_content(_write(tmp_path, data), FileFormat.XLSX)


def test_macro_enabled_workbook_is_rejected(tmp_path: Path) -> None:
    data = zip_bytes(
        {
            "[Content_Types].xml": b"<Types/>",
            "xl/workbook.xml": b"<workbook/>",
            "xl/vbaProject.bin": b"\x00macro",
        }
    )

    with pytest.raises(UnsupportedFileTypeError, match="Macro"):
        verify_content(_write(tmp_path, data), FileFormat.XLSX)


def test_zip_bomb_is_rejected_before_parsing(tmp_path: Path) -> None:
    # 20 MB of zeros compresses to ~20 KB: a ratio far above any real workbook.
    data = zip_bytes(
        {
            "[Content_Types].xml": b"<Types/>",
            "xl/workbook.xml": b"<workbook/>",
            "xl/worksheets/sheet1.xml": b"\x00" * (20 * 1024 * 1024),
        }
    )
    assert len(data) < 100_000

    with pytest.raises(MalformedDatasetError, match="compressed"):
        verify_content(_write(tmp_path, data), FileFormat.XLSX)


def test_encrypted_entries_are_rejected(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", b"<Types/>")
        archive.writestr("xl/workbook.xml", b"<workbook/>")
    raw = bytearray(buffer.getvalue())
    # Set the "encrypted" flag bit in every local and central directory header.
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (index := raw.find(signature, start)) != -1:
            raw[index + flag_offset] |= 0x1
            start = index + 4

    with pytest.raises(UnsupportedFileTypeError, match="Password"):
        verify_content(_write(tmp_path, bytes(raw)), FileFormat.XLSX)


# --- receive_upload ------------------------------------------------------------------


def test_receive_upload_never_uses_client_filename_on_disk(tmp_path: Path) -> None:
    received = receive_upload(
        io.BytesIO(SALES_CSV.encode()),
        filename="../../../../tmp/evil.csv",
        declared_content_type="text/csv",
        workdir=tmp_path,
        max_bytes=10_000,
    )

    assert received.display_name == "evil.csv"
    assert received.path == tmp_path / "upload.csv"
    assert received.path.parent == tmp_path
    assert sorted(p.name for p in tmp_path.iterdir()) == ["upload.csv"]
    assert received.content_type == "text/csv"
