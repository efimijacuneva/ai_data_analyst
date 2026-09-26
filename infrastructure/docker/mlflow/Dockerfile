# Local MLflow tracking server (ADR-011, Phase 7).
#
# The official image, plus the two drivers our backends need and that it does not ship:
# psycopg2 for the PostgreSQL backend store ("mlflow" database) and boto3 for the
# S3-compatible artifact store (SeaweedFS locally). Runs as a non-root user.
# Configuration comes from environment variables (see docker-compose.yml), so no
# credential appears in the command line.
FROM ghcr.io/mlflow/mlflow:v3.16.1

RUN pip install --no-cache-dir "psycopg2-binary==2.9.13" "boto3==1.43.102" \
    && useradd --uid 10002 --create-home --shell /usr/sbin/nologin mlflow

# No usage telemetry to MLflow's maintainers from the local server.
ENV MLFLOW_DISABLE_TELEMETRY=true \
    DO_NOT_TRACK=true

USER mlflow
WORKDIR /home/mlflow
EXPOSE 5000
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=10 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=3)"]
CMD ["mlflow", "server"]
