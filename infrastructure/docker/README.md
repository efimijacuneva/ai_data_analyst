# infrastructure/docker

Supporting configuration mounted into containers by `docker-compose.yml`. The application
Dockerfiles live next to their code (`backend/Dockerfile`, `frontend/Dockerfile`, per ADR-001).

Contents (and what is still planned):

- `postgres/init/`: creates the separate `mlflow` database next to the app database
- `mlflow/`: the local MLflow tracking server image: the official image plus pinned
  PostgreSQL and S3 drivers, non-root (ADR-011)
- nginx (frontend serving and the `/api` proxy) is configured in `frontend/nginx/`; the
  production stack and the EC2 host's files are in `infrastructure/aws/`
- Langfuse (ADR-012) needs no files here: the optional `observability` profile is
  defined in `docker-compose.yml` with the official images (`langfuse`/`langfuse-worker`
  4.46.0, ClickHouse, Redis, MinIO, its own Postgres); its secrets come from `.env` only
