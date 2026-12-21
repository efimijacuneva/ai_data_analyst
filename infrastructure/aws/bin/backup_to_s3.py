"""Upload complete database backups to the backup bucket, never replacing an object.

    python backup_to_s3.py --bucket NAME [--prefix postgres] [--dry-run] /backups/<name> ...

Run by ada-backup.sh in the `backup` tool service (the backend image: boto3, the instance
role). For each backup ``<name>`` (``ada-...`` or ``mlflow-...``, as backup.sh names them):

1. its checksum file must list exactly the dump and the manifest, and both must match;
2. the dump, the manifest, the checksum file and, if the restore drill passed these very
   files, the ``.verified`` marker are uploaded in that order to ``<prefix>/<db>/``, each with
   ``If-None-Match: *`` and its SHA-256, which S3 checks against what it received.

The bucket's policy refuses every write without ``If-None-Match`` (docs/aws.md), so a backup
in the bucket can never be replaced, by this script or anything else. An object that is
already there (412) was uploaded by an earlier run of the same backup: names are unique and
only the instance writes there. Exit 0 once every backup is in the bucket, 1 otherwise.
"""

import argparse
import base64
import hashlib
import re
import sys
from pathlib import Path
from typing import Any

NAME = re.compile(r"^(ada|mlflow)-\d{8}T\d{6}Z(-[0-9a-f]{6})?$")
CHUNK = 8 * 1024 * 1024
ALREADY_THERE = {"PreconditionFailed", "412"}


class BackupError(Exception):
    """A backup that is incomplete or changed: nothing of it is uploaded."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def files_to_upload(base: Path) -> list[tuple[Path, str]]:
    """The backup's files in upload order, each with its SHA-256 (hex)."""
    name = base.name
    if not NAME.match(name):
        raise BackupError(f"{name}: not a backup name")
    dump, manifest = base.with_name(f"{name}.dump"), base.with_name(f"{name}.manifest")
    sums, verified = base.with_name(f"{name}.sha256"), base.with_name(f"{name}.verified")
    for path in (dump, manifest, sums):
        if not path.is_file():
            raise BackupError(f"{path.name} is missing")
    pairs = [line.split("  ", 1) for line in sums.read_text().splitlines() if line]
    listed = {pair[-1]: pair[0] for pair in pairs}
    if set(listed) != {dump.name, manifest.name}:
        raise BackupError(f"{sums.name} does not list exactly the dump and the manifest")
    files = []
    for path in (dump, manifest):
        digest = _sha256(path)
        if digest != listed[path.name]:
            raise BackupError(f"{path.name} does not match its checksum")
        files.append((path, digest))
    files.append((sums, _sha256(sums)))
    if verified.is_file():
        if verified.read_text().split(" ", 1)[0] == files[-1][1]:
            files.append((verified, _sha256(verified)))
        else:
            _say(f"{verified.name} does not match these files: not uploaded")
    return files


def upload(client: Any, bucket: str, key: str, path: Path, digest: str) -> str:
    """'uploaded', or 'present' when the object exists already (it is never replaced)."""
    checksum = base64.b64encode(bytes.fromhex(digest)).decode()
    with path.open("rb") as body:
        try:
            client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*",
                              ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum)  # fmt: skip
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") in ALREADY_THERE:
                return "present"
            raise
    return "uploaded"


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")


def main(argv: list[str] | None = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", default="postgres")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("backups", nargs="+", type=Path)
    args = parser.parse_args(argv)

    plan: list[tuple[str, Path, str]] = []
    try:
        for base in args.backups:
            database = base.name.split("-", 1)[0]
            for path, digest in files_to_upload(base):
                plan.append((f"{args.prefix}/{database}/{path.name}", path, digest))
    except BackupError as exc:
        _say(f"refused, nothing uploaded: {exc}")
        return 1
    if args.dry_run:
        for key, _, _ in plan:
            _say(f"(dry run) s3://{args.bucket}/{key}")
        return 0
    if client is None:
        import boto3  # in the backend image

        client = boto3.client("s3")
    try:
        for key, path, digest in plan:
            outcome = upload(client, args.bucket, key, path, digest)
            _say(f"{outcome} s3://{args.bucket}/{key}")
    except Exception as exc:  # anything S3 or the network says: the backup is not off-site
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        _say(f"upload failed ({code}); the backup is not off the server")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
