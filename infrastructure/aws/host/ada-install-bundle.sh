#!/bin/sh
# ada-install-bundle: unpack a release's host bundle into /opt/ada/releases/<tag> (installed by
# the user data; run by the ada-<environment>-deploy document before bootstrap.sh or deploy.sh).
#
#   ada-install-bundle sha-<40 hex> sha256:<host>,sha256:<backend>,sha256:<frontend>,sha256:<mlflow> [--dry-run]
#
# --dry-run checks the arguments and what is installed, and says what it would do: it logs in to
# nothing, pulls nothing and writes nothing.
#
# A release is its four image digests, recorded when its images were pushed (ECR tags are
# immutable; the deploy workflow reads them from ECR). The bundle is pulled by its digest, and
# release.env records all four, so the release runs exactly those images (compose.production.yml)
# and can be rolled back to later from the host alone, without the registry or GitHub. A release
# that is installed already with the same digests is left as it is; other digests for an
# installed tag are refused (a tag never changes meaning).
set -eu

INSTANCE_ENV="${ADA_INSTANCE_ENV:-/etc/ada/instance.env}"
RELEASES="${ADA_ROOT:-/opt/ada}/releases"
[ -f "$INSTANCE_ENV" ] || { echo "$INSTANCE_ENV is missing: not an ADA host, nothing was done" >&2; exit 1; }
# shellcheck disable=SC1090
. "$INSTANCE_ENV"

tag="${1:-}"
digests="${2:-}"
dry_run="${3:-}"  # read before the digests are split into the positional parameters below
case "$dry_run" in ''|--dry-run) ;; *) echo "the third argument is --dry-run or nothing" >&2; exit 2 ;; esac
printf '%s\n' "$tag" | grep -q '^sha-[0-9a-f]\{40\}$' || { echo "the tag is sha-<40 hex digits>" >&2; exit 2; }
printf '%s\n' "$digests" | grep -q '^sha256:[0-9a-f]\{64\}\(,sha256:[0-9a-f]\{64\}\)\{3\}$' \
  || { echo "four image digests are required: host,backend,frontend,mlflow (sha256:...)" >&2; exit 2; }
old_ifs="$IFS"
IFS=,
# shellcheck disable=SC2086  # split on the commas on purpose
set -- $digests
IFS="$old_ifs"
host="$1" backend="$2" frontend="$3" mlflow="$4"

dest="$RELEASES/$tag"
wanted="$(printf '%s\n' \
  "ADA_IMAGE_TAG=$tag" \
  "ADA_SETTINGS_FILE=$dest/env/$ADA_ENVIRONMENT.env" \
  "ADA_HOST_DIGEST=$host" \
  "ADA_BACKEND_IMAGE=$ADA_REGISTRY/ai-data-analyst-backend:$tag@$backend" \
  "ADA_FRONTEND_IMAGE=$ADA_REGISTRY/ai-data-analyst-frontend:$tag@$frontend" \
  "ADA_MLFLOW_IMAGE=$ADA_REGISTRY/ai-data-analyst-mlflow:$tag@$mlflow")"
if [ -f "$dest/.installed" ]; then
  [ "$(cat "$dest/release.env")" = "$wanted" ] && { echo "installed already: $dest"; exit 0; }
  echo "release $tag is installed with other image digests: refused (a tag never changes meaning)" >&2
  exit 1
fi
if [ "$dry_run" = --dry-run ]; then
  echo "(dry run) would pull $ADA_REGISTRY/ai-data-analyst-host@$host and unpack it into $dest"
  exit 0
fi

aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "$ADA_REGISTRY" > /dev/null
image="$ADA_REGISTRY/ai-data-analyst-host@$host"
docker pull --quiet "$image" > /dev/null
mkdir -p "$RELEASES"
work="$(mktemp -d "$RELEASES/.install.XXXXXX")"
trap 'rm -rf "$work"' EXIT
cid="$(docker create "$image" none)"
docker cp "$cid:/bundle/." "$work"
docker rm "$cid" > /dev/null
printf '%s\n' "$wanted" > "$work/release.env"
chmod -R go-w "$work"
chmod 0755 "$work"
rm -rf "$dest"
mv "$work" "$dest"
trap - EXIT
touch "$dest/.installed"
echo "installed $dest"
