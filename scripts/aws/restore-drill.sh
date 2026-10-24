#!/bin/sh
# shellcheck disable=SC2016  # the backticks are JMESPath literals for --query, not shell
# Restore drill from S3, off the server (docs/runbook.md; A9 "s3_restore"). The owner, as the
# restore operator (an AWS CLI profile that assumes the restore role with MFA), downloads the
# newest complete backup of a database and restores it in a throwaway PostgreSQL container on
# the laptop with verify-backup.sh. The server's own .verified marker is not trusted.
#
#   sh scripts/aws/restore-drill.sh --bucket ada-acceptance-backups-<account> --database ada \
#       --profile ada-restore --region eu-central-1
#
# Writes nothing to AWS; removes its download folder at the end. The download is a full copy
# of the database: it stays the operator's alone (a 0700 folder, 0600 files).
set -eu
umask 077

BUCKET="" DATABASE="ada" PROFILE="" REGION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bucket) BUCKET="${2:-}"; shift 2 ;;
    --database) DATABASE="${2:-}"; shift 2 ;;
    --profile) PROFILE="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$BUCKET" ] && [ -n "$PROFILE" ] && [ -n "$REGION" ] || { echo "--bucket, --profile and --region are required" >&2; exit 2; }
case "$DATABASE" in ada|mlflow) ;; *) echo "--database is ada or mlflow" >&2; exit 2 ;; esac
a() { aws --profile "$PROFILE" --region "$REGION" "$@"; }

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# The newest backup whose checksum file exists (a backup is complete only then).
name="$(a s3api list-objects-v2 --bucket "$BUCKET" --prefix "postgres/$DATABASE/" \
  --query 'Contents[?ends_with(Key, `.sha256`)].Key' --output text | tr '\t' '\n' | sort | tail -n 1)"
[ -n "$name" ] || { echo "no complete backup of $DATABASE in $BUCKET" >&2; exit 1; }
base="$(basename "$name" .sha256)"
for suffix in dump manifest sha256; do
  a s3 cp --only-show-errors "s3://$BUCKET/postgres/$DATABASE/$base.$suffix" "$work/$base.$suffix"
done
echo "downloaded $base"

# The download is the operator's own (their uid, 0600 files in a 0700 folder): mounted
# read-only, copied by root into the container, and drilled there as postgres (verify-copy.sh).
MSYS_NO_PATHCONV=1 docker run --rm --network none --user 0 --cap-drop ALL --cap-add DAC_OVERRIDE \
  --cap-add CHOWN --cap-add SETUID --cap-add SETGID -v "$work:/in:ro" \
  -v "$ROOT/infrastructure/docker/postgres:/scripts:ro" \
  postgres:17-alpine@sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24 \
  sh /scripts/verify-copy.sh "/in/$base"
