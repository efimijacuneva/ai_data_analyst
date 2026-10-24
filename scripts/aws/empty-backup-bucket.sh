#!/bin/sh
# shellcheck disable=SC2016  # the backticks are JMESPath literals for --query, not shell
# Empty the backup bucket for its teardown, once Object Lock allows it (docs/runbook.md,
# "Teardown"). The owner's, with administrator credentials (the bucket policy lets only the
# administrators delete):
#
#   sh scripts/aws/empty-backup-bucket.sh --bucket ada-acceptance-backups-<account> --region eu-central-1
#   sh scripts/aws/empty-backup-bucket.sh --bucket ... --region ... --delete
#
# Without --delete it only lists. Every version and delete marker is listed (the AWS CLI v2
# reads every page and fails if one fails), and each version's retention read. While any
# version is still locked (its RetainUntilDate is in the future: GOVERNANCE, 1 day in
# acceptance), nothing is deleted: the dates are shown, and the way on is to wait. The
# governance bypass is never used, and terraform's force_destroy is not either (it would bypass
# the lock). Once nothing is locked, --delete removes every version and delete marker by its
# id, and the bucket is listed again: it must be empty before `terraform destroy` can remove it.
#
# Exit 0  empty (with --delete), or nothing is locked any more (without)
#      1  versions are still locked: nothing was deleted
#      2  an AWS error, or an object that is not a backup: nothing was deleted (or the deletion
#         stopped there), and nothing can be said
set -eu

BUCKET="" REGION="" DELETE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bucket) BUCKET="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    --delete) DELETE=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$BUCKET" ] && [ -n "$REGION" ] || { echo "--bucket and --region are required" >&2; exit 2; }
printf '%s\n' "$BUCKET" | grep -Eq '^ada-[a-z0-9-]+-backups-[0-9]{12}$' \
  || { echo "only an ADA backup bucket (ada-<environment>-backups-<account>)" >&2; exit 2; }
export AWS_PAGER=""
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
a() { aws --region "$REGION" --output text "$@"; }
stop() { echo "STOPPED: $*: nothing can be said" >&2; exit 2; }

versions() {  # key<TAB>version id, every version and delete marker; fails when the listing does
  listing="$(a s3api list-object-versions --bucket "$BUCKET" \
    --query '[Versions[].[Key,VersionId], DeleteMarkers[].[Key,VersionId]][]' 2> "$work/err")" || return 1
  printf '%s\n' "$listing" | sed '/^None$/d;/^$/d'
}

versions > "$work/versions" || stop "the versions could not be listed ($(head -n 1 "$work/err"))"
# The bucket holds the backups, and the object the pre-flight's policy check leaves
# (bin/backup_policy_check.py: postgres/_policy-check/<UTC stamp>-<8 hex>, locked like a backup).
# Their retention is checked like any other's below.
while IFS="$(printf '\t')" read -r key version; do
  printf '%s\n' "$key" | grep -Eq '^postgres/((ada|mlflow)/[A-Za-z0-9._-]+|_policy-check/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})$' \
    || stop "an object that is neither a backup nor the policy check's ($key): left for a person to look at"
  printf '%s\n' "$version" | grep -Eq '^[A-Za-z0-9._-]+$' || stop "an unexpected version id for $key"
done < "$work/versions"
total="$(wc -l < "$work/versions" | tr -d ' ')"
echo "$total versions and delete markers in $BUCKET"

now="$(date -u +%Y%m%d%H%M%S)"
locked=0
while IFS="$(printf '\t')" read -r key version; do
  if until="$(a s3api get-object-retention --bucket "$BUCKET" --key "$key" --version-id "$version" \
      --query 'Retention.RetainUntilDate' 2> "$work/err")"; then
    # The dates are UTC (+00:00): YYYY-MM-DDTHH:MM:SS as the number YYYYMMDDHHMMSS.
    if [ "$(printf '%s' "$until" | cut -c1-19 | tr -dc 0-9)" -gt "$now" ]; then
      echo "locked until $until: $key ($version)"
      locked=$((locked + 1))
    fi
  elif grep -Eq 'NoSuchObjectLockConfiguration|MethodNotAllowed|InvalidRequest' "$work/err"; then
    : # no retention on it (a delete marker, or an object written before the lock)
  else
    stop "the retention of $key could not be read ($(head -n 1 "$work/err"))"
  fi
done < "$work/versions"

if [ "$locked" -gt 0 ]; then
  echo "$locked versions are still locked: nothing was deleted. Wait until the last date above (the governance bypass is not used)."
  exit 1
fi
if [ "$DELETE" = 0 ]; then
  echo "nothing is locked any more: run again with --delete to empty the bucket"
  exit 0
fi

# Batches of up to 1000 (delete-objects' limit), each version by its id.
[ "$total" = 0 ] || split -l 1000 "$work/versions" "$work/batch."
for batch in "$work"/batch.*; do
  [ -f "$batch" ] || continue  # an empty bucket: no batch
  {
    printf '{"Quiet": true, "Objects": ['
    sep=""
    while IFS="$(printf '\t')" read -r key version; do
      printf '%s{"Key": "%s", "VersionId": "%s"}' "$sep" "$key" "$version"
      sep=", "
    done < "$batch"
    printf ']}\n'
  } > "$batch.json"
  errors="$(a s3api delete-objects --bucket "$BUCKET" --delete "file://$batch.json" \
    --query 'Errors[].[Key,Code]' 2> "$work/err")" || stop "a deletion failed ($(head -n 1 "$work/err"))"
  errors="$(printf '%s\n' "$errors" | sed '/^None$/d;/^$/d')"
  [ -z "$errors" ] || stop "some versions were not deleted: $errors"
done
versions > "$work/left" || stop "the bucket could not be listed again ($(head -n 1 "$work/err"))"
[ ! -s "$work/left" ] || stop "$(wc -l < "$work/left" | tr -d ' ') versions are still there"
echo "$BUCKET is empty: terraform destroy can remove it now"
