# infrastructure/docker

Supporting configuration mounted into containers by `docker-compose.yml`. The application
Dockerfiles live next to their code (`backend/Dockerfile`, `frontend/Dockerfile`, per ADR-001).

Contents (and what is still planned):

- `postgres/init/`: creates the separate `mlflow` database next to the app database (Phase 1/7)
- `mlflow/`: the local MLflow tracking server image: the official image plus pinned
  PostgreSQL and S3 drivers, non-root (Phase 7, ADR-011)
- `nginx/`: frontend serving and `/api` reverse-proxy config (Phase 10)
- `langfuse/`: the optional observability profile, following the official Langfuse compose (Phase 8)
