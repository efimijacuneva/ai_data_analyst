"""Render the instance user data with sample values, for ShellCheck and the tests (no Terraform).

    python3 infrastructure/aws/tests/render_user_data.py <out file>

Terraform's templatefile substitutes ${name} and turns $${ into ${; the template uses no
%{ } directives (refused here, so that this stays a faithful rendering). The host-level files
are inserted as they are, as compute.tf's file() calls insert them (never re-substituted).
"""

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
TEMPLATE = REPO / "infrastructure/terraform/modules/environment/user_data.sh.tftpl"
HOST = REPO / "infrastructure/aws/host"
FILES = {
    "imds_guard": "ada-imds-guard.sh", "secrets_gate": "ada-secrets-gate.sh", "docker_dropin": "docker-ada.conf",
    "guard_service": "ada-imds-guard.service", "guard_timer": "ada-imds-guard.timer",
    "install_bundle": "ada-install-bundle.sh",
}  # fmt: skip
SAMPLE = {
    "environment": "acceptance", "region": "eu-central-1",
    "registry": "123456789012.dkr.ecr.eu-central-1.amazonaws.com", "max_lifetime_hours": "8",
    "expires_on": "2026-11-30", "compose_version": "v5.6.1", "compose_sha256": "0" * 64,
}  # fmt: skip


def render(text: str, values: dict[str, str] | None = None) -> str:
    if "%{" in text:
        raise SystemExit("the template uses %{ } directives: render it with Terraform instead")
    values = {**SAMPLE, **{key: (HOST / name).read_text(encoding="utf-8") for key, name in FILES.items()},
              **(values or {})}  # fmt: skip
    # One pass, like templatefile: inserted values are never substituted again.
    return re.sub(r"\$\$\{|\$\{(\w+)\}", lambda m: "${" if m.group(1) is None else values[m.group(1)], text)


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(render(TEMPLATE.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
