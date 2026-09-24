"""Builders for test files and authenticated users."""

import io
import zipfile
from typing import Any

from fastapi.testclient import TestClient
from openpyxl import Workbook

UPLOAD = "/api/v1/datasets/upload"
DATASETS = "/api/v1/datasets"
PASSWORD = "correct-horse-battery-staple"
CSV_TYPE = "text/csv"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

SALES_CSV = (
    "order_id,order_date,region,category,quantity,unit_price,revenue\n"
    "1,2024-01-05,North,Books,2,10.5,21.0\n"
    "2,2024-01-17,South,Games,1,59.99,59.99\n"
    "3,2024-02-03,North,Books,3,10.5,31.5\n"
    "4,2024-02-20,East,Toys,5,4.0,20.0\n"
    "5,2024-03-11,South,Games,2,59.99,119.98\n"
)


def xlsx_bytes(rows: list[list[Any]], *, extra_sheet_rows: list[list[Any]] | None = None) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    for row in rows:
        sheet.append(row)
    if extra_sheet_rows is not None:
        other = workbook.create_sheet("Other")
        for row in extra_sheet_rows:
            other.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def zip_bytes(entries: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def register_and_login(client: TestClient, email: str) -> dict[str, str]:
    registered = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert registered.status_code == 201, registered.text
    login = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def upload(
    client: TestClient,
    headers: dict[str, str],
    content: bytes,
    *,
    filename: str = "sales.csv",
    content_type: str = CSV_TYPE,
    data: dict[str, str] | None = None,
) -> Any:
    return client.post(
        UPLOAD,
        headers=headers,
        files={"file": (filename, content, content_type)},
        data=data or {},
    )
