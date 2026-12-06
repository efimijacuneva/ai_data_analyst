#!/bin/sh
# Write the stack's settings and secrets into tmpfs (/run/ada), from SSM Parameter Store.
# Run by bootstrap.sh on the first deployment, then by ada-secrets.service at every boot,
# before Docker and ada-stack.service (docs/aws.md, "Secrets"). Running it again writes the
# same files (each replaced in one rename).
#
#   fetch-secrets.sh [--dry-run]
#
# Parameters, all under /ada/<environment>/ (the instance role may read only these):
#   secret/postgres_password secret/migrator_password secret/app_password
#   secret/mlflow_password secret/jwt_secret secret/redis_password     (SecureString, aws/ssm)
#   config/app_bucket config/backup_bucket config/log_group config/registry   (String, Terraform)
# and, optionally, the language model (scripts/aws/set-llm.sh; none of them: the settings
# file's provider, the offline demo model):
#   config/llm_provider config/llm_model [config/llm_base_url]   (String)
#   secret/llm_api_key                                              (SecureString, aws/ssm)
# Secret values are created by scripts/aws/init-secrets.sh (hexadecimal, so they need no
# quoting in a URL or a file), never by Terraform. No value is ever printed or logged, and
# these files are in tmpfs (/run). They do not stay off the disk altogether: Docker copies
# a container's environment (the env_file values) into its configuration under
# /var/lib/docker/containers (root only, on the encrypted root volume), and PostgreSQL keeps
# the roles' password hashes in its data volume (docs/security.md, "Secrets on the host").
# Files: config.env, app.env, migrate.env, postgres.env, mlflow.env, llm.env (root only) and
# redis.conf (readable by the redis container). The model's settings go into config.env (the
# API needs the provider for the daily limit); its key into llm.env, which only the worker
# reads (the one process that calls the model).
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) ADA_DRY_RUN=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
require_host
PREFIX="/ada/$ADA_ENVIRONMENT"

if [ "$ADA_DRY_RUN" = 1 ]; then
  say "(dry run) would read $PREFIX/secret/* and $PREFIX/config/* into $ADA_RUN"
  exit 0
fi

umask 077
mkdir -p "$ADA_RUN"
params="$(aws ssm get-parameters-by-path --region "$AWS_REGION" --path "$PREFIX/" --recursive \
  --with-decryption --query 'Parameters[].[Name,Value]' --output text)" \
  || die "Parameter Store could not be read"

value() {
  printf '%s\n' "$params" | awk -F '\t' -v name="$PREFIX/$1" '$1 == name { print $2 }'
}

missing=""
for name in secret/postgres_password secret/migrator_password secret/app_password \
  secret/mlflow_password secret/jwt_secret secret/redis_password; do
  printf '%s' "$(value "$name")" | grep -Eq '^[0-9a-f]{32,128}$' || missing="$missing $name"
done
for name in config/app_bucket config/backup_bucket config/log_group config/registry; do
  printf '%s' "$(value "$name")" | grep -Eq '^[A-Za-z0-9./:_-]+$' || missing="$missing $name"
done
# The language model: all of its parameters, or none.
llm_provider="$(value config/llm_provider)"
llm_model="$(value config/llm_model)"
llm_base_url="$(value config/llm_base_url)"
if [ -n "$llm_provider" ]; then
  case "$llm_provider" in
    anthropic | openai_compatible) ;;
    *) missing="$missing config/llm_provider" ;;
  esac
  printf '%s' "$llm_model" | grep -Eq '^[A-Za-z0-9._:/-]{1,200}$' || missing="$missing config/llm_model"
  if [ "$llm_provider" = openai_compatible ] || [ -n "$llm_base_url" ]; then
    printf '%s' "$llm_base_url" | grep -Eq '^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$' \
      || missing="$missing config/llm_base_url"
  fi
  printf '%s' "$(value secret/llm_api_key)" | grep -Eq '^[A-Za-z0-9_-]{16,512}$' \
    || missing="$missing secret/llm_api_key"
elif [ -n "$llm_model$llm_base_url$(value secret/llm_api_key)" ]; then
  missing="$missing config/llm_provider"
fi
[ -z "$missing" ] || die "missing or malformed parameters (names only):$missing"

write() {  # file, mode, group: content from stdin, replaced atomically
  install -m "$2" -g "$3" /dev/null "$ADA_RUN/$1.tmp"
  cat > "$ADA_RUN/$1.tmp"
  mv "$ADA_RUN/$1.tmp" "$ADA_RUN/$1"
}

{
  cat <<EOF
ADA_ENVIRONMENT=$ADA_ENVIRONMENT
ADA_AWS_REGION=$AWS_REGION
AWS_REGION=$AWS_REGION
AWS_DEFAULT_REGION=$AWS_REGION
ADA_APP_BUCKET=$(value config/app_bucket)
AWS_S3_BUCKET=$(value config/app_bucket)
ADA_BACKUP_BUCKET=$(value config/backup_bucket)
ADA_LOG_GROUP=$(value config/log_group)
ADA_REGISTRY=$(value config/registry)
EOF
  if [ -n "$llm_provider" ]; then
    printf 'LLM_PROVIDER=%s\nLLM_MODEL=%s\n' "$llm_provider" "$llm_model"
    [ -z "$llm_base_url" ] || printf 'LLM_BASE_URL=%s\n' "$llm_base_url"
  fi
} | write config.env 0400 0
if [ -n "$llm_provider" ]; then
  write llm.env 0400 0 <<EOF
LLM_API_KEY=$(value secret/llm_api_key)
EOF
else
  write llm.env 0400 0 <<EOF
# No language-model key: the settings file's provider applies (scripts/aws/set-llm.sh).
EOF
fi
write app.env 0400 0 <<EOF
DATABASE_URL=postgresql+psycopg://ada_app:$(value secret/app_password)@postgres:5432/ada
JWT_SECRET=$(value secret/jwt_secret)
CELERY_BROKER_URL=redis://:$(value secret/redis_password)@redis:6379/0
EOF
write migrate.env 0400 0 <<EOF
MIGRATION_DATABASE_URL=postgresql+psycopg://ada_migrator:$(value secret/migrator_password)@postgres:5432/ada
EOF
write postgres.env 0400 0 <<EOF
POSTGRES_PASSWORD=$(value secret/postgres_password)
ADA_MIGRATOR_PASSWORD=$(value secret/migrator_password)
ADA_APP_PASSWORD=$(value secret/app_password)
ADA_MLFLOW_PASSWORD=$(value secret/mlflow_password)
EOF
write mlflow.env 0400 0 <<EOF
MLFLOW_BACKEND_STORE_URI=postgresql://ada_mlflow:$(value secret/mlflow_password)@postgres:5432/mlflow
EOF
# The redis image (Alpine) runs the server as uid 999, gid 1000 once it has prepared /data:
# readable through that group. Group 999 left Redis unable to open it ("Permission denied", exit
# 1 at once). On the host only root reaches the file ($ADA_RUN is 0700, umask 077 above).
write redis.conf 0440 1000 <<EOF
requirepass $(value secret/redis_password)
EOF
params=""
say "settings and secrets written to $ADA_RUN (values not shown)"
