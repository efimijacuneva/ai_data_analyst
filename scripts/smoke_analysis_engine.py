"""Smoke test for the analytical engine, against a running local stack.

Standard library only (Python 3.10+), so it runs on the host without installing
anything:

    python scripts/smoke_analysis_engine.py --base-url http://localhost:8000

It registers a throwaway user, uploads sample_data/sales.csv, runs valid analysis
plans, shows that invalid/malicious plans are rejected, and that another user
cannot query the dataset. Exit code 0 means every check passed.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, NoReturn

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data" / "sales.csv"
PASSWORD = "smoke-test-password-42"
REGISTRATION_FAILED = 3  # exit code: the throwaway account could not be registered
failures: list[str] = []


def call(base: str, method: str, path: str, token: str | None = None, body: Any = None,
         raw: bytes | None = None, content_type: str = "application/json") -> tuple[int, Any]:
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(f"{base}{path}", data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", content_type)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def login(base: str, email: str) -> str:
    """Register a new throwaway account and return its access token.

    A refused registration stops the script (exit code 3) with the API's status, error code,
    message and, when rate limited, how long to wait, instead of a misleading failed login.
    """
    status, body = call(base, "POST", "/api/v1/auth/register", body={"email": email, "password": PASSWORD})
    if status != 201:
        registration_failed(base, email, status, body)
    status, body = call(base, "POST", "/api/v1/auth/login", body={"email": email, "password": PASSWORD})
    assert status == 200, body
    return str(body["access_token"])


def registration_failed(base: str, email: str, status: int, body: Any) -> NoReturn:
    # The API's error format: {"error": {"code", "message", "request_id", "details"}}; a rate
    # limit puts {"retry_after_seconds": n} in details (the same value as Retry-After).
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        error = {}
    details = error.get("details")
    retry_after = details.get("retry_after_seconds") if isinstance(details, dict) else None
    message = error.get("message", body if body is not None else "no response body")
    lines = [f"Could not register the test account {email}: HTTP {status} "
             f"{error.get('code', 'no error code')}: {message}"]
    if status == 429:
        wait = (f"Wait {retry_after} s (about {-(-retry_after // 60)} min)" if isinstance(retry_after, int)
                else "Wait a while")
        lines.append(f"{wait}, then run the script again. Every run registers new accounts, and the API "
                     "allows REGISTER_MAX_PER_IP_PER_HOUR registrations (10 by default) per client address "
                     "per hour.")
    elif status == 409:
        lines.append("That email is already registered. Run the script again: each run names its "
                     "accounts after the current time.")
    elif status >= 500:
        lines.append(f"Check that the API at {base} is running and ready ({base}/ready).")
    else:
        lines.append("The API rejected the request; check that the scripts match the running API version.")
    print("\n".join(lines), file=sys.stderr)
    raise SystemExit(REGISTRATION_FAILED)


def upload_csv(base: str, token: str, path: Path) -> str:
    boundary = uuid.uuid4().hex
    payload = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
        f"Content-Type: text/csv\r\n\r\n"
    ).encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    status, body = call(base, "POST", "/api/v1/datasets/upload", token, raw=payload,
                        content_type=f"multipart/form-data; boundary={boundary}")
    assert status == 201, body
    return str(body["dataset"]["id"])


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")
    if not condition:
        failures.append(label)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    base = parser.parse_args().base_url.rstrip("/")
    stamp = int(time.time())

    print("1. Authenticate and upload sample_data/sales.csv")
    owner = login(base, f"engine-owner-{stamp}@example.com")
    dataset = upload_csv(base, owner, SAMPLE)
    print(f"   dataset_id = {dataset}")
    query_path = f"/api/v1/datasets/{dataset}/query"

    print("2. Valid plan: revenue by product category (highest first)")
    plan = {
        "group_by": [{"column": "product_category"}],
        "aggregations": [
            {"function": "sum", "column": "revenue", "alias": "revenue"},
            {"function": "count", "alias": "orders"},
        ],
        "order_by": [{"field": "revenue", "direction": "desc"}],
    }
    print("   plan:", json.dumps(plan))
    status, body = call(base, "POST", query_path, owner, {"plan": plan})
    check("returns 200", status == 200, str(status))
    if status == 200:
        print("   columns:", [(c["name"], c["type"]) for c in body["columns"]])
        for row in body["rows"]:
            print(f"     {row[0]:<12} revenue={row[1]:>12,.2f}  orders={row[2]}")
        print("   sql:", body["query"]["sql"].replace("\n", " "))
        check("6 categories, sorted by revenue", body["row_count"] == 6
              and body["rows"] == sorted(body["rows"], key=lambda r: -r[1]))

    print("3. Valid plan: monthly revenue in 2024 (date grouping + range filter)")
    status, body = call(base, "POST", query_path, owner, {"plan": {
        "filters": [{"column": "order_date", "op": "between", "low": "2024-01-01", "high": "2024-12-31"}],
        "group_by": [{"column": "order_date", "granularity": "month", "alias": "month"}],
        "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
    }})
    check("12 monthly rows", status == 200 and body["row_count"] == 12, f"{status}")
    if status == 200:
        print("   first/last:", body["rows"][0], body["rows"][-1])

    print("4. Rejected plans")
    cases = [
        ("unknown column", {"select": ["revenu"], "limit": 5}, "INVALID_ANALYSIS_PLAN"),
        ("SUM of a text column", {"aggregations": [{"function": "sum", "column": "region", "alias": "x"}]}, "INVALID_ANALYSIS_PLAN"),
        ("raw SQL field", {"sql": "DROP TABLE users"}, "VALIDATION_ERROR"),
        ("injected operator", {"filters": [{"column": "region", "op": "= 'x' OR 1=1 --", "value": "a"}]}, "VALIDATION_ERROR"),
        ("unknown function", {"aggregations": [{"function": "read_csv", "column": "revenue", "alias": "x"}]}, "VALIDATION_ERROR"),
        ("5,010 raw rows (over the 1,000 cap)", {"select": ["order_id"]}, "RESULT_TOO_LARGE"),
    ]
    for label, bad_plan, code in cases:
        status, body = call(base, "POST", query_path, owner, {"plan": bad_plan})
        got = (body or {}).get("error", {}).get("code")
        check(f"{label} -> 422 {code}", status == 422 and got == code, f"{status} {got}")
        if got == "INVALID_ANALYSIS_PLAN":
            print("     details:", body["error"]["details"])

    print("5. Injection through a value is inert")
    status, body = call(base, "POST", query_path, owner, {"plan": {
        "filters": [{"column": "region", "op": "eq", "value": "North' OR '1'='1"}],
        "aggregations": [{"function": "count", "alias": "n"}],
    }})
    check("count is 0 (value compared literally)", status == 200 and body["rows"] == [[0]], str(body and body.get("rows")))

    print("6. Another user cannot query the dataset")
    intruder = login(base, f"engine-intruder-{stamp}@example.com")
    status, body = call(base, "POST", query_path, intruder, {"plan": {"aggregations": [{"function": "count", "alias": "n"}]}})
    check("404 DATASET_NOT_FOUND", status == 404 and body["error"]["code"] == "DATASET_NOT_FOUND", str(status))

    print("\nRESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
