# syntax=docker/dockerfile:1.7
#
# Backend image, used by the API and the Celery worker (same code, same user).
#   target "dev"     - dev dependencies + tooling, source bind-mounted by Compose
#   target "runtime" - production image: runtime dependencies only (default target)

ARG PYTHON_IMAGE=python:3.12-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.18

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    # MLflow 3 sends anonymous usage telemetry to its maintainers by default; the
    # application never phones home, so it is switched off in every image.
    MLFLOW_DISABLE_TELEMETRY=true \
    DO_NOT_TRACK=true \
    # pyarrow's allocator (mimalloc) reserves memory 1 GiB at a time and, where the kernel
    # overcommits, commits each reservation at once. A child's memory limit (RLIMIT_DATA,
    # app/core/isolation.py) counts committed memory: a limit of about 1 GiB was then all
    # taken by the first reservation, and on the AWS host (UPLOAD_MAX_MEMORY_MB=1024) every
    # upload's child aborted, even for a 15-row file. Committed on use, the limit counts the data.
    MIMALLOC_ARENA_EAGER_COMMIT=0

# The application package is importable from every process, whatever its entrypoint: the
# Celery CLI only puts the working directory on sys.path while loading -A, and the ML
# training processes (forkserver children) import app.* by name.
ENV PYTHONPATH=/app

# Debian's security fixes released since the base image was built.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app

WORKDIR /app

# ---------------------------------------------------------------------------
FROM base AS builder
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --compile-bytecode

# ---------------------------------------------------------------------------
FROM base AS dev
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project
COPY --chown=app:app . .
RUN chown app:app /app
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--reload", "--no-access-log"]

# ---------------------------------------------------------------------------
FROM base AS runtime
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
