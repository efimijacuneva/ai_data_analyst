"""Check, as the instance role, that the backup bucket enforces what docs/aws.md says.

    python backup_policy_check.py --bucket NAME [--prefix postgres/_policy-check]

Run on the instance by backup-policy-check.sh (the `ada-ops` document, at the pre-flight),
in the `backup` tool service: the backend image's boto3 with the instance role, through the VPC
endpoint. Every request below is a real request to S3; each must get exactly the expected
answer:

    a write without If-None-Match                   refused (403)
    a write of a new object with If-None-Match      accepted
    the same write again                            refused (412): never replaced
    deleting, reading, listing, changing retention  refused (403)

It leaves one small object under the prefix (locked like any backup, then expired by the
lifecycle rule). Exit 0 only if every answer is the expected one; one JSON line per check.
"""

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

DENIED = {"AccessDenied", "403"}
EXISTS = {"PreconditionFailed", "412"}


def _code(exc: Exception) -> str:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__))


def run_checks(client: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    key = f"{prefix}/{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    checks = [
        ("write without If-None-Match is refused", DENIED,
         lambda: client.put_object(Bucket=bucket, Key=f"{key}-unconditional", Body=b"x")),
        ("write of a new object with If-None-Match is accepted", None,
         lambda: client.put_object(Bucket=bucket, Key=key, Body=b"x", IfNoneMatch="*")),
        ("the same write again is refused: never replaced", EXISTS,
         lambda: client.put_object(Bucket=bucket, Key=key, Body=b"y", IfNoneMatch="*")),
        ("delete is refused", DENIED, lambda: client.delete_object(Bucket=bucket, Key=key)),
        ("read is refused", DENIED, lambda: client.get_object(Bucket=bucket, Key=key)),
        ("list is refused", DENIED, lambda: client.list_objects_v2(Bucket=bucket, Prefix=prefix)),
        ("shortening the retention is refused", DENIED,
         lambda: client.put_object_retention(Bucket=bucket, Key=key, Retention={
             "Mode": "GOVERNANCE", "RetainUntilDate": datetime.now(UTC) + timedelta(minutes=1)})),
    ]  # fmt: skip
    results = []
    for name, expected, call in checks:
        try:
            call()
            outcome = "accepted"
        except Exception as exc:  # the answer is what is being checked
            outcome = _code(exc)
        ok = outcome == "accepted" if expected is None else outcome in expected
        results.append({"check": name, "ok": ok, "answer": outcome})
    return results


def main(argv: list[str] | None = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", default="postgres/_policy-check")
    args = parser.parse_args(argv)
    if client is None:
        import boto3  # in the backend image

        client = boto3.client("s3")
    results = run_checks(client, args.bucket, args.prefix)
    for result in results:
        sys.stdout.write(json.dumps(result) + "\n")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
