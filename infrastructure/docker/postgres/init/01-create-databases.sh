#!/bin/sh
# Runs once, when the Postgres data volume is first initialised (docker-entrypoint-initdb.d).
# Idempotent, so it can also be re-run manually:
#   docker compose exec postgres sh /docker-entrypoint-initdb.d/01-create-databases.sh
#
#   ${POSTGRES_DB}       application database (created by the image itself)
#   ${POSTGRES_DB}_test  isolated database for the automated test suite
#   mlflow               MLflow tracking backend store (used from Phase 7)
set -eu

create_database() {
  db="$1"
  exists=$(psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -tAc \
    "SELECT 1 FROM pg_database WHERE datname = '$db'")
  if [ "$exists" = "1" ]; then
    echo "database '$db' already exists"
  else
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
      -c "CREATE DATABASE \"$db\" OWNER \"$POSTGRES_USER\""
    echo "created database '$db'"
  fi
}

create_database "${POSTGRES_DB}_test"
create_database "mlflow"
