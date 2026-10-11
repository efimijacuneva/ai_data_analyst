"""Compare a real-model run with the offline baseline, by category.

    docker compose run --rm --no-deps worker python -m evals.compare eval-runs/<name>

Reads a run directory (store.py), runs the scripted baseline on the same cases (the offline
fake provider: free, no model is called), and writes ``comparison.md`` and
``comparison.json`` into the run directory; the Markdown is also printed.

Offline, a case passes when the code around the model works (validation, repair, grounding,
fallbacks). With a real model it also needs the model to route, plan and summarise well, so
the two columns answer different questions: read a real-model failure by its layer. The
offline-only cases (injected failures) have no real-model counterpart and are listed apart.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from evals import __main__ as cli
from evals.cases import CATEGORIES, DEFAULT_CASES, CaseFile, load_cases
from evals.runner import LAYERS, CaseResult, run_suite
from evals.store import CaseRecord, RunStore, sha256_file

MARKDOWN_FILE = "comparison.md"
JSON_FILE = "comparison.json"


def _layer_counts(layers: list[dict[str, str]]) -> dict[str, list[int]]:
    """Per layer: [passed, applicable]."""
    return {
        layer: [
            sum(item.get(layer) == "pass" for item in layers),
            sum(item.get(layer) in ("pass", "fail") for item in layers),
        ]
        for layer in LAYERS
    }


def _fact_only_causes(record: CaseRecord) -> set[str]:
    narrative = record.narrative
    assert narrative is not None  # noqa: S101 - checked by the caller
    causes = {f"grounding: {issue.kind}" for issue in narrative.rejected_issues}
    causes |= {f"output: {issue.code}" for issue in narrative.rejected_output_issues}
    if not causes:
        codes = [c.error_code for c in record.calls if c.task == "report" and c.error_code]
        causes = {f"call: {codes[-1]}" if codes else "not written by the model"}
    return causes


def _usage(records: list[CaseRecord]) -> dict[str, Any]:
    calls = [call for record in records for call in record.calls]
    by_task = []
    for task in ("route", "plan", "ml_plan", "report"):
        mine = [call for call in calls if call.task == task]
        if not mine:
            continue
        tokens = [call.usage.total or 0 for call in mine]
        by_task.append(
            {
                "task": task,
                "calls": len(mine),
                "errors": sum(call.status == "error" for call in mine),
                "tokens": sum(tokens),
                "average_tokens": round(sum(tokens) / len(mine)),
                "largest": max(tokens),
                "average_latency_ms": round(sum(call.latency_ms for call in mine) / len(mine)),
            }
        )
    total = sum(call.usage.total or 0 for call in calls)
    return {
        "calls": len(calls),
        "errors": sum(call.status == "error" for call in calls),
        "input_tokens": sum(call.usage.input or 0 for call in calls),
        "output_tokens": sum(call.usage.output or 0 for call in calls),
        "total_tokens": total,
        "tokens_per_case": round(total / len(records)) if records else 0,
        "by_task": by_task,
    }


def compare(run_dir: Path, cases_path: Path, dataset_path: Path) -> dict[str, Any]:
    store = RunStore(run_dir)
    manifest = store.read_manifest()
    if manifest is None:
        raise ValueError(f"{run_dir} is not a run directory (no manifest.json)")
    records = store.completed()
    loaded = load_cases(cases_path)
    compared = [
        case for case in loaded.cases if case.id in records and records[case.id].outcome == "scored"
    ]
    # Finished but not scored (a request too large for the provider's tier): their calls
    # still count in the usage figures, which describe what the run spent.
    too_large = [
        records[case.id]
        for case in loaded.cases
        if case.id in records and records[case.id].outcome == "too_large"
    ]
    if not compared:
        raise ValueError(f"{run_dir} has no finished case to compare yet")
    baseline = run_suite(
        CaseFile(dataset=loaded.dataset, cases=compared), dataset_path, cli._settings()
    )
    offline: dict[str, CaseResult] = {result.id: result for result in baseline.results}
    real = [records[case.id] for case in compared]

    categories = []
    for category in CATEGORIES:
        mine = [record for record in real if record.category == category]
        if not mine:
            continue
        categories.append(
            {
                "category": category,
                "cases": len(mine),
                "offline_passed": sum(offline[r.id].passed for r in mine),
                "real_passed": sum(r.passed for r in mine),
                "real_layers": _layer_counts([dict(r.layers) for r in mine]),
            }
        )
    narratives = [r for r in real if r.narrative is not None]
    fact_only = [r for r in narratives if r.narrative and r.narrative.source == "fact_only"]
    llm_text = [r for r in narratives if r.narrative and r.narrative.source == "llm"]
    planned = [r for r in real if r.planning_attempts > 0]
    offline_only = [case for case in loaded.cases if case.scripted_only]
    finished = sorted(r.finished_at for r in real)
    return {
        "run": {
            "directory": run_dir.name,
            "provider": manifest.provider,
            "model": manifest.model,
            "prompt_versions": manifest.prompt_versions,
            "settings": manifest.settings,
            "first_finished": finished[0],
            "last_finished": finished[-1],
            "cases_file_changed": sha256_file(cases_path) != manifest.cases_sha256,
        },
        "overall": {
            "cases": len(real),
            "offline_passed": sum(offline[r.id].passed for r in real),
            "real_passed": sum(r.passed for r in real),
            "offline_layers": _layer_counts([dict(offline[r.id].layers) for r in real]),
            "real_layers": _layer_counts([dict(r.layers) for r in real]),
        },
        "categories": categories,
        "regressions": [
            {"id": r.id, "category": r.category, "reasons": r.reasons}
            for r in real
            if offline[r.id].passed and not r.passed
        ],
        "improvements": [
            {"id": r.id, "category": r.category}
            for r in real
            if r.passed and not offline[r.id].passed
        ],
        "usage": _usage(real + too_large),
        "planning": {
            "cases_planned": len(planned),
            "repaired": sum(r.planning_attempts > 1 for r in planned),
        },
        "narratives": {
            "written": len(narratives),
            "llm_first_attempt": sum(
                bool(r.narrative and r.narrative.llm_attempts == 1) for r in llm_text
            ),
            "llm_after_regeneration": sum(
                bool(r.narrative and r.narrative.llm_attempts > 1) for r in llm_text
            ),
            "fact_only": len(fact_only),
            "fact_only_causes": dict(
                sorted(Counter(c for r in fact_only for c in _fact_only_causes(r)).items())
            ),
        },
        "offline_only": {
            "cases": len(offline_only),
            "categories": sorted({case.category for case in offline_only}),
        },
        "too_large": [record.id for record in too_large],
        "not_run": [
            case.id for case in loaded.cases if not case.scripted_only and case.id not in records
        ],
        "not_in_case_file": sorted(set(records) - {case.id for case in loaded.cases}),
    }


def _ratio(pair: list[int]) -> str:
    passed, applicable = pair
    return f"{passed}/{applicable}" if applicable else "-"


def render_markdown(data: dict[str, Any]) -> str:
    run, overall, usage = data["run"], data["overall"], data["usage"]
    prompts = " · ".join(f"{task} {version}" for task, version in run["prompt_versions"].items())
    lines = [
        f"# Real-model evaluation: {run['provider']} · {run['model']}",
        "",
        f"Run `{run['directory']}` · {overall['cases']} case(s) finished · "
        f"{run['first_finished']} to {run['last_finished']} (UTC)  ",
        f"Prompts: {prompts}  ",
        f"Offline baseline: the scripted fake provider on the same {overall['cases']} case(s), "
        "computed when this comparison was made.",
    ]
    if run["cases_file_changed"]:
        lines += [
            "",
            "**Warning:** the case file changed after this run started; expectations may differ.",
        ]
    lines += [
        "",
        "## Overall",
        "",
        "| | Offline (scripted) | Real model |",
        "|---|---|---|",
        f"| Cases passed | {overall['offline_passed']}/{overall['cases']} | "
        f"{overall['real_passed']}/{overall['cases']} |",
    ]
    lines += [
        f"| {layer.capitalize()} layer | {_ratio(overall['offline_layers'][layer])} | "
        f"{_ratio(overall['real_layers'][layer])} |"
        for layer in LAYERS
    ]
    lines += [
        "",
        "## By category",
        "",
        "| Category | Cases | Offline | Real | Real: analytics | Real: plan | Real: narrative |",
        "|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {row['category']} | {row['cases']} | {row['offline_passed']}/{row['cases']} | "
        f"{row['real_passed']}/{row['cases']} | "
        + " | ".join(_ratio(row["real_layers"][layer]) for layer in LAYERS)
        + " |"
        for row in data["categories"]
    ]
    lines += ["", "## Passing offline, failing with the real model", ""]
    if not data["regressions"]:
        lines.append("None.")
    for item in data["regressions"]:
        lines.append(f"- `{item['id']}` ({item['category']})")
        lines += [f"  - {reason}" for reason in item["reasons"]]
    if data["improvements"]:
        lines += ["", "## Failing offline, passing with the real model", ""]
        lines += [f"- `{item['id']}` ({item['category']})" for item in data["improvements"]]
    lines += [
        "",
        "## Real-model usage",
        "",
        "| Task | Calls | Errors | Tokens | Average | Largest | Average latency |",
        "|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {row['task']} | {row['calls']} | {row['errors']} | {row['tokens']:,} | "
        f"{row['average_tokens']:,} | {row['largest']:,} | {row['average_latency_ms']:,} ms |"
        for row in usage["by_task"]
    ]
    planning, narratives = data["planning"], data["narratives"]
    causes = ", ".join(f"{cause} ({n})" for cause, n in narratives["fact_only_causes"].items())
    lines += [
        "",
        f"Total: {usage['calls']} calls ({usage['errors']} failed), {usage['total_tokens']:,} "
        f"tokens ({usage['input_tokens']:,} in, {usage['output_tokens']:,} out); "
        f"{usage['tokens_per_case']:,} per case on average.",
        "",
        f"Planning: a second plan was needed in {planning['repaired']} of "
        f"{planning['cases_planned']} planned case(s).",
        "",
        f"Summaries: {narratives['written']} written; by the model on the first attempt "
        f"{narratives['llm_first_attempt']}, after one regeneration "
        f"{narratives['llm_after_regeneration']}, fact-only {narratives['fact_only']}."
        + (f" Why fact-only: {causes}." if causes else ""),
        "",
        "## Not compared",
        "",
        f"- Offline only (injected failures a real model cannot be asked for): "
        f"{data['offline_only']['cases']} case(s) in "
        f"{', '.join(data['offline_only']['categories']) or '-'}.",
        f"- Not scored, a request larger than the provider's tier accepts (HTTP 413): "
        f"{', '.join(data['too_large']) or 'none'}.",
        f"- Not run yet: {', '.join(data['not_run']) or 'none'}.",
    ]
    if data["not_in_case_file"]:
        lines.append(f"- No longer in the case file: {', '.join(data['not_in_case_file'])}.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.compare", description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--dataset", type=Path, default=None)
    args = parser.parse_args(argv)
    dataset = args.dataset or cli._default_dataset(load_cases(args.cases).dataset)
    try:
        data = compare(args.run_dir, args.cases, dataset)
    except ValueError as exc:
        parser.error(str(exc))
    markdown = render_markdown(data)
    (args.run_dir / MARKDOWN_FILE).write_text(markdown, encoding="utf-8")
    (args.run_dir / JSON_FILE).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
