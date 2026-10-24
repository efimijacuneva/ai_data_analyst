# The host bundle: everything the EC2 host runs besides the application images (the production
# compose file, its settings, the host scripts, systemd units, the CloudWatch agent's
# configuration, the PostgreSQL scripts, and the acceptance harness with its inputs). Built and
# pushed by .github/workflows/deploy.yml with the same immutable tag as the application images;
# unpacked by ada-install-bundle (Terraform user data) into /opt/ada/releases/<tag>. Never run:
# it has no program.
#
#   docker build -f infrastructure/aws/host-bundle.Dockerfile -t <repo>:sha-<sha> .
#
# The build context is the repository; host-bundle.Dockerfile.dockerignore lets in only the
# files below (never .env, infrastructure/docker/.env.prodlike, Terraform or benchmark output).
FROM scratch
COPY infrastructure/aws/compose.production.yml /bundle/compose.production.yml
COPY infrastructure/aws/env/ /bundle/env/
COPY --chmod=0755 infrastructure/aws/bin/ /bundle/bin/
COPY infrastructure/aws/systemd/ /bundle/systemd/
COPY infrastructure/aws/cloudwatch-agent.json /bundle/cloudwatch-agent.json
COPY infrastructure/aws/caddy/ /bundle/caddy/
COPY --chmod=0755 infrastructure/docker/postgres/backup.sh infrastructure/docker/postgres/restore.sh infrastructure/docker/postgres/verify-backup.sh infrastructure/docker/postgres/prepare-backups.sh infrastructure/docker/postgres/verify-copy.sh infrastructure/docker/postgres/wait-final-server.sh /bundle/postgres/
COPY infrastructure/docker/postgres/production.conf infrastructure/docker/postgres/check-setup.sql /bundle/postgres/
COPY --chmod=0755 infrastructure/docker/postgres/production/ /bundle/postgres/production/
# The acceptance harness (scripts/acceptance.py) and what it drives: its own ROOT is acceptance/.
COPY scripts/acceptance.py scripts/memory_benchmark.py scripts/job_client.py scripts/smoke_agent_workflow.py scripts/smoke_analysis_engine.py scripts/smoke_ml_workflow.py scripts/smoke_jobs.py /bundle/acceptance/scripts/
COPY sample_data/ /bundle/acceptance/sample_data/
COPY frontend/e2e/smoke.mjs /bundle/acceptance/frontend/e2e/smoke.mjs
