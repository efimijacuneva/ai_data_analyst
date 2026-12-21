# Local MLflow tracking server (ADR-011).
#
# The official image, plus the two drivers our backends need and that it does not ship:
# psycopg (3) for the PostgreSQL backend store ("mlflow" database) and boto3 for the
# S3-compatible artifact store (SeaweedFS locally). Runs as a non-root user.
# psycopg 3, not psycopg2: the image's SQLAlchemy 2.1 opens a postgresql:// URI with it.
# Configuration comes from environment variables (see docker-compose.yml), so no
# credential appears in the command line.
# 3.18.0: 3.16.1 has CRITICAL findings fixed in 3.17.0. A newer MLflow can bring schema
# migrations: an existing database needs `mlflow db upgrade` once (a new one is created current).
FROM ghcr.io/mlflow/mlflow:v3.18.0

# Debian's security fixes released since the base image was built, a newer setuptools (the
# image's 79.0.1 bundles copies of jaraco.context and wheel with known findings), then the
# two drivers.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --upgrade "setuptools==84.2.1" \
    && pip install --no-cache-dir "psycopg[binary]==3.3.6" "boto3==1.43.102" \
    && useradd --uid 10002 --create-home --shell /usr/sbin/nologin mlflow

# No usage telemetry to MLflow's maintainers from the local server.
ENV MLFLOW_DISABLE_TELEMETRY=true \
    DO_NOT_TRACK=true

# No server-side job system. MLflow 3 starts it by default for its GenAI features (LLM
# evaluation, scorers, prompt optimisation): a job runner and seven huey consumers, each a
# full Python process, about 1.3 GB in all. The application only tracks runs and stores and
# loads model artifacts, which the web server handles on its own.
ENV MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false \
    MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS=false

USER mlflow
WORKDIR /home/mlflow
EXPOSE 5000
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=10 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=3)"]
CMD ["mlflow", "server"]
