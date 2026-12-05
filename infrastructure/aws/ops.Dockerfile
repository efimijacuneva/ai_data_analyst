# The owner's operator tools in one container (docs/runbook.md; Windows: scripts/aws/ops.ps1):
# the AWS CLI, Terraform and the scripts/aws/*.sh scripts, run with the owner's own short-lived
# `aws login` session (ADR-037). Nothing is installed on the laptop but Docker and the AWS CLI.
#
#   docker build -t ada-ops:local -f infrastructure/aws/ops.Dockerfile scripts/aws
#
# Terraform's AWS provider (the AWS SDK for Go v2) cannot read an `aws login` session itself:
# the entrypoint gives it a credential_process profile, which asks this AWS CLI for the
# session's current credentials whenever they run out (they last 15 minutes).

FROM hashicorp/terraform@sha256:4d1b496a256f2989bccdb04b9104a4ede97234b10fba90259e173e905ec4fb58 AS terraform
# 1.17.0, the same image as validate.sh

FROM amazon/aws-cli@sha256:ada60c30ec4b9883051944b5bdc75a4cf3f7efd848b5e106a70bb4bdef373aa0
# 2.42.7 (Amazon Linux 2023): `aws login` needs 2.32.0 or later

RUN dnf install -y --setopt=install_weak_deps=False openssl findutils gawk tar gzip \
    && dnf clean all && rm -rf /var/cache/dnf
COPY --from=terraform /bin/terraform /usr/local/bin/terraform
COPY ops-entrypoint.sh /usr/local/bin/ada-ops
RUN chmod 0755 /usr/local/bin/ada-ops

ENV CHECKPOINT_DISABLE=1
WORKDIR /repo
ENTRYPOINT ["/usr/local/bin/ada-ops"]
