"""Phase 5/6 smoke test for the LangGraph analysis workflow (no API key needed).

Standard library only (Python 3.10+):

    python scripts/smoke_agent_workflow.py --base-url http://localhost:8000

Uploads sample datasets, runs the workflow with registered example questions, and prints
the generated AnalysisPlan, AnalysisResult, VisualizationSpec and ReportData. Then shows
an unsupported question, a plan the validator rejects, and a cross-user request. Works
with the default offline LLM provider (LLM_PROVIDER=fake) and AGENT_PLANNER=deterministic;
for a real provider use smoke_llm_workflow.py.
Exit code 0 means every check passed.
"""

import argparse
import json
import sys
import time
from pathlib import Path

from smoke_analysis_engine import call, check, failures, login, upload_csv

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"


def ask(base: str, token: str, dataset: str, question: str) -> tuple[int, dict]:  # type: ignore[type-arg]
    return call(base, "POST", f"/api/v1/datasets/{dataset}/workflow", token, {"question": question})


def show(title: str, value: object) -> None:
    print(f"   {title}: {json.dumps(value, default=str)[:600]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    base = parser.parse_args().base_url.rstrip("/")
    stamp = int(time.time())

    print("1-3. Authenticate and upload sample_data/sales.csv and customers.csv")
    owner = login(base, f"phase5-owner-{stamp}@example.com")
    sales = upload_csv(base, owner, SAMPLES / "sales.csv")
    customers = upload_csv(base, owner, SAMPLES / "customers.csv")
    print(f"   sales={sales}  customers={customers}")

    print('4-9. Workflow: "total revenue by category" on sales')
    status, body = ask(base, owner, sales, "total revenue by category")
    check("200 succeeded", status == 200 and body.get("status") == "succeeded", str(status))
    if status == 200:
        print("   nodes:", " -> ".join(s["node"] for s in body["steps"]))
        show(f"AnalysisPlan (planner={body['planner']})", body["analysis_plan"])
        result = body["analysis_result"]
        show("AnalysisResult.columns", result["columns"])
        for row in result["rows"]:
            print(f"      {row[0]:<12} {row[1]:>12,.2f}")
        show("VisualizationSpec", body["visualization_spec"])
        report = body["report_data"]
        show("ReportData.key_metrics", report["key_metrics"])
        show("ReportData.provenance.sql", report["provenance"]["sql"])
        show("ReportData.narrative", report.get("narrative"))
        check("bar chart of revenue by category", body["visualization_spec"]["chart_type"] == "bar")
        check("top category is Electronics", result["rows"][0][0] == "Electronics")

    print('   Workflow: "monthly revenue trend" on sales')
    status, body = ask(base, owner, sales, "monthly revenue trend")
    check("24 months as a line chart", status == 200 and body["analysis_result"]["row_count"] == 24
          and body["visualization_spec"]["chart_type"] == "line", str(status))

    print("10. Rejections")
    status, body = ask(base, owner, sales, "which region should we expand into?")
    code = (body or {}).get("error", {}).get("code")
    check("unsupported question -> 422 UNSUPPORTED_REQUEST",
          status == 422 and code == "UNSUPPORTED_REQUEST", f"{status} {code}")

    status, body = ask(base, owner, customers, "total revenue by category")
    error = (body or {}).get("error", {})
    # INVALID_ANALYSIS_PLAN with one attempt; PLANNING_ATTEMPTS_EXHAUSTED after repair rounds.
    check("sales plan on customers data -> 422 rejected by the validator",
          status == 422 and error.get("code") in {"INVALID_ANALYSIS_PLAN", "PLANNING_ATTEMPTS_EXHAUSTED"},
          f"{status} {error.get('code')}")
    if error.get("details"):
        show("issues", error["details"]["issues"])
        nodes = [s["node"] for s in error["details"]["steps"]]
        print("   nodes:", " -> ".join(nodes))
        check("the executor was never reached", "analysis_executor" not in nodes)

    print("11. Another user's dataset")
    intruder = login(base, f"phase5-intruder-{stamp}@example.com")
    status, body = ask(base, intruder, sales, "total revenue by category")
    check("404 DATASET_NOT_FOUND", status == 404 and body["error"]["code"] == "DATASET_NOT_FOUND", str(status))

    print("\nRESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
