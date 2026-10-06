"""Command line: run the evaluation cases and print a report.

    docker compose run --rm api python -m evals                  # baseline, offline, free
    docker compose run --rm api python -m evals --json /tmp/eval.json
    docker compose run --rm worker python -m evals --mode configured  # the configured provider

The baseline needs no database, storage, network or API key. ``--mode configured`` calls
the provider configured by LLM_PROVIDER (it spends credits; roughly 3-4 calls per case).
Exit status: 0 when every case that ran passed, 1 otherwise.
"""

import argparse
import os
import sys
from pathlib import Path

from app.agents.demo import demo_responder
from app.core.config import Settings, get_settings
from app.llm.factory import build_llm_provider
from evals.cases import DEFAULT_CASES, load_cases
from evals.runner import run_suite, write_json

# Only for a run outside Compose: the evaluation touches no database or bucket, but the
# settings object requires them.
_PLACEHOLDERS = {
    "DATABASE_URL": "postgresql+psycopg://unused@localhost/unused",
    "JWT_SECRET": "evaluation-only-placeholder-secret-0123456789",
    "AWS_S3_BUCKET": "unused-bucket",
}


def _settings() -> Settings:
    for name, value in _PLACEHOLDERS.items():
        os.environ.setdefault(name, value)
    return get_settings()


def _default_dataset(name: str) -> Path:
    base = os.environ.get("SAMPLE_DATA_DIR")
    if base:
        return Path(base) / name
    return Path(__file__).resolve().parents[2] / "sample_data" / name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    parser.add_argument("--mode", choices=["scripted", "configured"], default="scripted")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None, help="also write the report as JSON")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    dataset = args.dataset or _default_dataset(cases.dataset)
    settings = _settings()
    provider = None
    if args.mode == "configured":
        provider = build_llm_provider(settings, fake_responder=demo_responder)
        if provider.name == "fake":
            sys.stderr.write("warning: LLM_PROVIDER=fake; the configured run uses the demo model\n")
    report = run_suite(cases, dataset, settings, mode=args.mode, provider=provider)
    sys.stdout.write(report.render() + "\n")
    if args.json is not None:
        write_json(report, args.json)
    return 0 if report.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
