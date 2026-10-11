"""Command line: run the evaluation cases and print a report.

    docker compose run --rm api python -m evals                  # baseline, offline, free
    docker compose run --rm api python -m evals --json /tmp/eval.json
    docker compose run --rm api python -m evals --only avg-performance,top-3-study-hours

    # The provider configured by LLM_PROVIDER (the key is in the worker only). Paced, within a
    # daily token budget, and resumable: run the same command again to continue.
    docker compose run --rm --no-deps worker python -m evals --mode configured \\
        --run-dir eval-runs/<name> [--only ids | --category name] [--max-cases N] [--dry-run]

The baseline needs no database, storage, network or API key. ``--mode configured`` spends
credits: normally 3 calls per analysis case, at most 5; ``--dry-run`` shows the expected calls
and tokens without calling the model. Compare a run with the baseline: ``python -m
evals.compare eval-runs/<name>``.

Exit status: 0 when every selected case ran and passed, 1 when a case failed, 3 when a
configured run stopped early or has cases left (run the same command to resume), 4 when the
run directory cannot be used (another run's, or a damaged record); 2 is a usage error.
"""

import argparse
import os
import sys
from pathlib import Path

from app.agents.demo import demo_responder
from app.core.config import Settings, get_settings
from app.llm.factory import build_llm_provider
from evals.cases import CATEGORIES, DEFAULT_CASES, CaseFile, load_cases
from evals.pacing import Pacer, PacingLimits, UsageLedger
from evals.runner import dataset_files, dry_run, run_paced, run_suite, select_cases, write_json
from evals.store import RunStore, RunStoreError, build_manifest

EXIT_UNFINISHED = 3
EXIT_OTHER_RUN = 4
# Only meaningful for a configured run (pacing, budget, resumable results).
_CONFIGURED_OPTIONS = (
    "run_dir",
    "max_cases",
    "rpm",
    "tpm_budget",
    "daily_token_budget",
    "case_reserve",
    "dry_run",
)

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


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return value


def _ids(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _log(message: str) -> None:
    sys.stderr.write(message + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--mode", choices=["scripted", "configured"], default="scripted")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None, help="also write the report as JSON")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--only", type=_ids, default=None, help="comma-separated case ids")
    selection.add_argument(
        "--category", action="append", choices=CATEGORIES, help="repeat for several"
    )
    configured = parser.add_argument_group("configured runs (paced, budgeted, resumable)")
    configured.add_argument(
        "--run-dir", type=Path, default=None, help="where finished cases are kept (required)"
    )
    configured.add_argument("--max-cases", type=_positive, default=None)
    defaults = PacingLimits()
    configured.add_argument(
        "--rpm", type=_positive, default=None, help=f"default {defaults.requests_per_minute}"
    )
    configured.add_argument(
        "--tpm-budget", type=_positive, default=None, help=f"default {defaults.tokens_per_minute}"
    )
    configured.add_argument(
        "--daily-token-budget",
        type=_positive,
        default=None,
        help=f"per UTC day, default {defaults.daily_tokens}",
    )
    configured.add_argument(
        "--case-reserve", type=int, default=None, help=f"default {defaults.case_reserve}"
    )
    configured.add_argument(
        "--dry-run", action="store_true", help="show what would run; no model call"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.mode == "scripted":
        given = [
            name
            for name in _CONFIGURED_OPTIONS
            if getattr(args, name) is not None and getattr(args, name) is not False
        ]
        if given:
            option = "--" + given[0].replace("_", "-")
            parser.error(f"{option} applies to --mode configured only")
    elif args.run_dir is None:
        parser.error("--mode configured needs --run-dir (e.g. eval-runs/<name>)")

    loaded = load_cases(args.cases)
    try:
        cases = select_cases(loaded, ids=args.only or (), categories=args.category or ())
    except ValueError as exc:
        parser.error(str(exc))
    dataset = args.dataset or _default_dataset(loaded.dataset)
    settings = _settings()
    if args.mode == "scripted":
        report = run_suite(cases, dataset, settings)
        sys.stdout.write(report.render() + "\n")
        if args.json is not None:
            write_json(report, args.json)
        return 0 if report.failed == 0 else 1

    try:
        limits = PacingLimits(
            **{
                key: value
                for key, value in {
                    "requests_per_minute": args.rpm,
                    "tokens_per_minute": args.tpm_budget,
                    "daily_tokens": args.daily_token_budget,
                    "case_reserve": args.case_reserve,
                }.items()
                if value is not None
            }
        )
    except ValueError as exc:
        parser.error(str(exc))
    return _configured(args, loaded, cases, dataset, settings, limits)


def _configured(
    args: argparse.Namespace,
    loaded: CaseFile,
    cases: CaseFile,
    dataset: Path,
    settings: Settings,
    limits: PacingLimits,
) -> int:
    provider = build_llm_provider(settings, fake_responder=demo_responder)
    store = RunStore(args.run_dir)
    pacer = None
    if provider.name == "fake":
        _log("warning: LLM_PROVIDER=fake; the configured run uses the demo model (not paced)")
    else:
        pacer = Pacer(UsageLedger(store.usage_path), limits, log=_log)
    manifest = build_manifest(provider, args.cases, dataset_files(loaded, dataset), settings)
    existing = store.read_manifest()
    differences = existing.differences(manifest) if existing is not None else []
    if differences:
        _log(
            "error: this run directory belongs to a different run (use a new --run-dir): "
            + "; ".join(differences)
        )
        return EXIT_OTHER_RUN
    try:
        if args.dry_run:
            sys.stdout.write(dry_run(cases, store, pacer=pacer, max_cases=args.max_cases) + "\n")
            return 0
        store.open(manifest)
        outcome = run_paced(
            cases,
            dataset,
            settings,
            provider,
            store,
            pacer=pacer,
            max_cases=args.max_cases,
            log=_log,
        )
    except RunStoreError as exc:
        _log(f"error: {exc}")
        return EXIT_OTHER_RUN
    except KeyboardInterrupt:
        _log("Stopped. Finished cases are saved: run the same command to resume.")
        return EXIT_UNFINISHED
    sys.stdout.write(outcome.report.render() + "\n")
    lines = [f"Finished by this command: {outcome.ran} case(s), {outcome.tokens:,} tokens."]
    if pacer is not None:
        used = pacer.used_today()
        lines.append(
            f"Spent today (UTC, every call incl. interrupted cases): {used.requests} requests, "
            f"{used.tokens:,} of {pacer.limits.daily_tokens:,} tokens."
        )
    if outcome.not_scored:
        lines.append(
            f"Not scored, a request too large for the provider's tier (shown as SKIP): "
            f"{', '.join(outcome.not_scored)}."
        )
    if outcome.stop_reason is not None:
        lines.append(f"Stopped early: {outcome.stop_reason}.")
    if outcome.pending:
        lines.append(
            f"{len(outcome.pending)} case(s) still to run: run the same command to resume."
        )
    sys.stdout.write("\n".join(lines) + "\n")
    if args.json is not None:
        write_json(outcome.report, args.json)
    if outcome.stop_reason is not None or outcome.pending:
        return EXIT_UNFINISHED
    return 0 if outcome.report.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
