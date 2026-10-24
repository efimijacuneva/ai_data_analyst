#!/bin/sh
# Production cluster setup (docs/database.md), run once by the postgres image on an empty
# data directory. Three identities, each with only what it needs:
#
#   ada_migrator  owns the application database and its schema; runs Alembic, nothing else
#   ada_app       the API and the workers: reads and writes rows, never changes the schema
#   ada_mlflow    the MLflow server: owns its own database, cannot reach the application's
#
# The image's superuser (POSTGRES_USER) is for administration and backups only. No test
# database is created. Passwords come from the environment and reach psql as variables,
# quoted by psql itself, never as SQL text.
set -eu

: "${ADA_MIGRATOR_PASSWORD:?}" "${ADA_APP_PASSWORD:?}" "${ADA_MLFLOW_PASSWORD:?}"
APP_DB="${ADA_DATABASE:-ada}"
MLFLOW_DB="${ADA_MLFLOW_DATABASE:-mlflow}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v migrator_password="$ADA_MIGRATOR_PASSWORD" -v app_password="$ADA_APP_PASSWORD" \
  -v mlflow_password="$ADA_MLFLOW_PASSWORD" -v app_db="$APP_DB" -v mlflow_db="$MLFLOW_DB" <<'SQL'
CREATE ROLE ada_migrator LOGIN PASSWORD :'migrator_password' CONNECTION LIMIT 5;
CREATE ROLE ada_app LOGIN PASSWORD :'app_password' CONNECTION LIMIT 20;
CREATE ROLE ada_mlflow LOGIN PASSWORD :'mlflow_password' CONNECTION LIMIT 10;
CREATE DATABASE :"app_db" OWNER ada_migrator;
CREATE DATABASE :"mlflow_db" OWNER ada_mlflow;
REVOKE ALL ON DATABASE :"app_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"mlflow_db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"app_db" TO ada_app;
SQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$APP_DB" <<'SQL'
-- Only the migrator creates objects; the application gets rows, not schema.
ALTER SCHEMA public OWNER TO ada_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ada_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ada_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ada_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO ada_app;
SQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$MLFLOW_DB" <<'SQL'
-- MLflow creates and migrates its own tables at start-up, in its own database only.
ALTER SCHEMA public OWNER TO ada_mlflow;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL

# Memory and durability settings live in a versioned file mounted at this path; every start
# of the cluster reads it (changes apply on the next restart).
echo "include_if_exists = '/etc/postgresql/production.conf'" >> "$PGDATA/postgresql.conf"

# Last: the evidence that everything above completed (bootstrap.sh waits for it, then checks
# the roles, privileges and effective settings themselves). A volume an interrupted first start
# left without it is refused there, never dropped.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -v app_db="$APP_DB" <<'SQL'
COMMENT ON DATABASE :"app_db" IS 'ada: initialised by production/01-roles-and-databases.sh';
SQL
