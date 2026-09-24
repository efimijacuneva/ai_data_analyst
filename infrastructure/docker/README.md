# infrastructure/docker

Supporting configuration mounted into containers by `docker-compose.yml`. The application
Dockerfiles live next to their code (`backend/Dockerfile`, `frontend/Dockerfile`, per ADR-001).

Planned contents:

- `postgres/init/`: creates the separate `mlflow` database next to the app database (Phase 1/7)
- `nginx/`: frontend serving and `/api` reverse-proxy config (Phase 10)
- `langfuse/`: the optional observability profile, following the official Langfuse compose (Phase 8)
