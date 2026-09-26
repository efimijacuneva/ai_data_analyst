"""Phase 6 OPT-IN smoke test against a REAL LLM provider (costs provider credits).

Not part of the test suite. The API server does the LLM calls with the provider
configured in YOUR local .env; this script never sees, reads or prints an API key.

    # .env (git-ignored), then restart the api container:
    #   LLM_PROVIDER=anthropic        (or openai_compatible + LLM_BASE_URL)
    #   LLM_MODEL=<model id>
    #   LLM_API_KEY=<your key>
    docker compose up -d --force-recreate api
    python scripts/smoke_llm_workflow.py --base-url http://localhost:8000

Standard library only (Python 3.10+). Steps: authenticate, upload a sample dataset, ask
a natural-language question (not one of the offline demo questions), run the LangGraph
workflow, print the AnalysisPlan, the deterministic AnalysisResult, the
VisualizationSpec, the grounded report and the provider/model/usage metadata.

Exit code: 0 = succeeded with a grounding-checked LLM narrative; 1 = the workflow
failed (routing, planning, validation, execution) or the narrative did not pass the
grounding check; 2 = the server is not using a real provider (use --allow-fake to
dry-run this script against the offline demo model).
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from smoke_analysis_engine import login, upload_csv

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"
DEFAULT_QUESTION = "Which product categories brought in the most revenue? Show the top 5."
# Route + up to 3 planning attempts + 2 narrative attempts, each bounded by
# LLM_TIMEOUT_SECONDS x (1 + LLM_MAX_RETRIES) on the server.
REQUEST_TIMEOUT_SECONDS = 900


def ask(base: str, token: str, dataset: str, question: str) -> tuple[int, Any]:
    request = urllib.request.Request(
        f"{base}/api/v1/datasets/{dataset}/workflow",
        data=json.dumps({"question": question}).encode(),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def section(title: str, value: Any) -> None:
    print(f"\n== {title} ==")
    print(json.dumps(value, indent=2, default=str)[:4000])


def usage_table(calls: list[dict[str, Any]]) -> None:
    print("\n== LLM calls (provider / model / usage) ==")
    for c in calls:
        usage = c.get("usage") or {}
        print(
            f"  {c['task']:<7} attempt={c['attempt']} {c['status']:<5} "
            f"{c['provider']}/{c['model']} prompt={c['prompt_version']} "
            f"tokens in={usage.get('input')} out={usage.get('output')} total={usage.get('total')} "
            f"latency={c['latency_ms']}ms{' error=' + c['error_code'] if c.get('error_code') else ''}"
        )
    total = sum((c.get("usage") or {}).get("total") or 0 for c in calls)
    print(f"  total tokens: {total}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--dataset", default="sales.csv", choices=["sales.csv", "customers.csv", "churn.csv"])
    parser.add_argument("--question", default=DEFAULT_QUESTION)
    parser.add_argument("--allow-fake", action="store_true", help="accept the offline fake provider")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    print("1. Authenticate (new throwaway user)")
    token = login(base, f"phase6-llm-{int(time.time())}@example.com")
    print(f"2. Upload sample_data/{args.dataset}")
    dataset = upload_csv(base, token, SAMPLES / args.dataset)
    print(f"3. Question: {args.question!r}")
    print("4. Running the workflow (the server calls the LLM provider) ...")
    started = time.perf_counter()
    status, body = ask(base, token, dataset, args.question)
    print(f"   HTTP {status} in {time.perf_counter() - started:.1f}s")

    error = (body or {}).get("error") or {}
    details = error.get("details") or {}
    calls = body["llm_calls"] if status == 200 else details.get("llm_calls") or []
    if {c["provider"] for c in calls} <= {"fake"} and not args.allow_fake:
        print("\nThe server is not using a real provider (LLM_PROVIDER=fake or AGENT_PLANNER=deterministic).")
        print("Configure a real provider in .env and restart the api container, or pass --allow-fake.")
        return 2

    if status != 200:
        section("Workflow failed", {k: error.get(k) for k in ("code", "message")} | {
            "status": details.get("status"), "node": details.get("node"),
            "issues": details.get("issues"), "analysis_plan": details.get("analysis_plan"),
        })
        usage_table(calls)
        print("\nRESULT: FAILED (workflow did not succeed)")
        return 1

    print("   nodes:", " -> ".join(s["node"] for s in body["steps"]))
    section("5. AnalysisPlan (produced by the LLM, validated)", body["analysis_plan"])
    section("   Validation", body["validation"])
    result = body["analysis_result"]
    section("6. AnalysisResult (deterministic, DuckDB)", {
        "columns": result["columns"], "row_count": result["row_count"],
        "truncated": result["truncated"], "rows": result["rows"][:20],
        "sql": result["query"]["sql"], "parameters": result["query"]["parameters"],
    })
    section("7. VisualizationSpec", body["visualization_spec"])
    report = body["report_data"]
    narrative = report["narrative"]
    section("8. Grounded report", {
        "narrative": narrative, "key_metrics": report["key_metrics"], "warnings": body["warnings"],
    })
    usage_table(calls)

    grounded = narrative["source"] == "llm" and narrative["grounding"] == "passed"
    valid = bool(body["validation"] and body["validation"]["valid"])
    print(f"\n   plan valid: {valid}   narrative grounded: {grounded} (source={narrative['source']})")
    if not (valid and grounded):
        print("RESULT: FAILED (validation or grounding)")
        return 1
    print("RESULT: PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
