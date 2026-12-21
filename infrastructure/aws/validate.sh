#!/bin/sh
# Every local check of the AWS infrastructure and deployment files, in pinned containers (CI's
# "Infrastructure" job runs exactly this). No AWS credentials, no AWS call, no Terraform plan:
#
#   sh infrastructure/aws/validate.sh        # from the repository root (Linux, macOS, Git Bash)
#
# 1. terraform fmt -check, then init -backend=false and validate of every root
# 2. trivy config on the Terraform (accepted findings: infrastructure/terraform/.trivyignore.yaml)
# 3. ShellCheck on every shell script, the rendered user data included
# 4. docker compose config of the production stack, with placeholder files
# 5. the host scripts', backup tools', leftovers check's and acceptance harness's tests (backend
#    dev image; a fake host that starts empty, with failure injection)
# 6. a fresh host: the rendered user data, then the first deployment, run for real in a
#    throwaway container (only Docker, AWS and systemd are stand-ins)
# 7. backups and restores under real Linux users, modes and capabilities (postgres image)
# 8. actionlint on the workflows
set -eu

TERRAFORM_IMAGE="hashicorp/terraform@sha256:4d1b496a256f2989bccdb04b9104a4ede97234b10fba90259e173e905ec4fb58"  # 1.17.0
TRIVY_IMAGE="aquasec/trivy@sha256:790fd66d1697395d8693d1acaa1ea702406a20f109b6fc7bac8db623eca6c06c"  # 0.76.1
SHELLCHECK_IMAGE="koalaman/shellcheck@sha256:bb596a0d169b85ddd81d8b6d3a2ff6d5baf5fca10b97f575ebc647c3dff62b3d"  # 0.11.0
ACTIONLINT_IMAGE="rhysd/actionlint@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667"  # 1.7.12
BACKEND_DEV_IMAGE="${BACKEND_DEV_IMAGE:-ai-data-analyst-backend:dev}"
PYTHON="${PYTHON:-python3}"

export MSYS_NO_PATHCONV=1  # Git Bash: keep container paths as they are
repo="$(pwd -W 2> /dev/null || pwd)"  # the path Docker sees (Windows needs the drive form)
[ -f infrastructure/aws/validate.sh ] || { echo "run from the repository root" >&2; exit 2; }
work="$(mktemp -d)"
work_host="$(cd "$work" && (pwd -W 2> /dev/null || pwd))"  # for Docker and native tools on Windows
cache="${TF_PLUGIN_CACHE:-$work/plugins}"
mkdir -p "$cache"
cache_host="$(cd "$cache" && (pwd -W 2> /dev/null || pwd))"
# Terraform runs as root in its container: on Linux (CI) the providers it caches in $work are
# root's, and only a container can remove them (Docker Desktop's mounts hide this on Windows).
cleanup() {
  docker run --rm -v "$work_host:/w" --entrypoint rm "$TERRAFORM_IMAGE" -rf /w/plugins 2> /dev/null || :
  rm -rf "$work"
}
trap cleanup EXIT
failed=""
step() {
  name="$1"
  shift
  echo "== $name"
  if "$@"; then echo "ok: $name"; else echo "FAILED: $name"; failed="$failed
  - $name"; fi
}

# The environment module reads the host-level files (infrastructure/aws/host) into the user
# data, so Terraform sees the whole infrastructure folder.
terraform_checks() {
  docker run --rm -v "$repo/infrastructure:/infra" -w /infra/terraform "$TERRAFORM_IMAGE" fmt -check -recursive || return 1
  for root in bootstrap shared environments/acceptance; do
    docker run --rm -v "$repo/infrastructure:/infra" -v "$cache_host:/cache" \
      -e TF_PLUGIN_CACHE_DIR=/cache -e TF_IN_AUTOMATION=1 -w "/infra/terraform/$root" "$TERRAFORM_IMAGE" \
      init -backend=false -input=false -no-color > "$work/init.log" 2>&1 || { cat "$work/init.log"; return 1; }
    docker run --rm -v "$repo/infrastructure:/infra" -v "$cache_host:/cache" \
      -e TF_PLUGIN_CACHE_DIR=/cache -w "/infra/terraform/$root" "$TERRAFORM_IMAGE" validate -no-color || return 1
  done
}

# The code, not the plans ops.ps1 saves (git-ignored): a plan holds the same resources, under
# paths the accepted findings do not name.
trivy_config() {
  docker run --rm -v "$repo/infrastructure:/infra:ro" "$TRIVY_IMAGE" config --quiet \
    --skip-dirs '**/.terraform' --skip-files '**/*.tfplan' \
    --ignorefile /infra/terraform/.trivyignore.yaml --exit-code 1 /infra/terraform
}

shellcheck_all() {
  "$PYTHON" infrastructure/aws/tests/render_user_data.py "$work_host/user-data.sh" || return 1
  docker run --rm -v "$repo:/repo:ro" -v "$work_host:/w:ro" -w /repo "$SHELLCHECK_IMAGE" -x \
    -P infrastructure/aws/bin infrastructure/aws/bin/*.sh infrastructure/aws/host/*.sh \
    infrastructure/aws/validate.sh infrastructure/docker/postgres/*.sh \
    infrastructure/docker/postgres/production/*.sh scripts/aws/*.sh /w/user-data.sh
}

compose_config() {
  mkdir -p "$work/run"
  for file in config.env app.env migrate.env postgres.env mlflow.env llm.env redis.conf; do : > "$work/run/$file"; done
  tag="sha-0000000000000000000000000000000000000000"
  digest="sha256:0000000000000000000000000000000000000000000000000000000000000000"
  registry="123456789012.dkr.ecr.eu-central-1.amazonaws.com"
  cat > "$work/interp.env" <<EOF
ADA_AWS_REGION=eu-central-1
ADA_LOG_GROUP=/ada/acceptance/containers
ADA_IMAGE_TAG=$tag
ADA_BACKEND_IMAGE=$registry/ai-data-analyst-backend:$tag@$digest
ADA_FRONTEND_IMAGE=$registry/ai-data-analyst-frontend:$tag@$digest
ADA_MLFLOW_IMAGE=$registry/ai-data-analyst-mlflow:$tag@$digest
ADA_SETTINGS_FILE=env/acceptance.env
ADA_APP_BUCKET=ada-acceptance-app-example
ADA_RUN_DIR=$work_host/run
EOF
  docker compose -p ada -f infrastructure/aws/compose.production.yml --env-file "$work_host/interp.env" \
    --profile tools --profile public config --quiet
}

infrastructure_tests() {
  docker run --rm --user 0 --network none -v "$repo:/repo:ro" -w /repo -e PYTHONDONTWRITEBYTECODE=1 \
    "$BACKEND_DEV_IMAGE" python -m pytest -q -p no:cacheprovider infrastructure/aws/tests
}

fresh_host() {
  docker run --rm --user 0 --network none -v "$repo:/repo:ro" -w /repo -e PYTHONDONTWRITEBYTECODE=1 \
    "$BACKEND_DEV_IMAGE" python infrastructure/aws/tests/fresh_host.py
}

permissions() {
  "$PYTHON" infrastructure/aws/tests/permissions_check.py
}

actionlint_all() {
  docker run --rm -v "$repo:/repo:ro" -w /repo "$ACTIONLINT_IMAGE" -color
}

step "terraform fmt and validate" terraform_checks
step "trivy config (Terraform)" trivy_config
step "shellcheck" shellcheck_all
step "production compose config" compose_config
step "infrastructure tests" infrastructure_tests
step "fresh host (user data, then the first deployment)" fresh_host
step "backup permissions (real Linux users and capabilities)" permissions
step "actionlint" actionlint_all

if [ -n "$failed" ]; then
  echo "FAILED:$failed"
  exit 1
fi
echo "all infrastructure checks passed"
