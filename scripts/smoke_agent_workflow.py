"""Smoke test for the LangGraph analysis workflow, run as background jobs (no API key).

Standard library only (Python 3.10+). Needs the api, redis and worker services:

    python scripts/smoke_agent_workflow.py --base-url http://localhost:8000

Uploads sample datasets, submits registered example questions as analysis jobs (the
worker runs the workflow), waits for them, and prints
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

from job_client import run_job
from smoke_analysis_engine import check, failures, login, upload_csv

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"


def ask(base: str, token: str, dataset: str, question: str) -> tuple[str, dict]:  # type: ignore[type-arg]
    """(job status, workflow result or failure details); "rejected" if not accepted."""
    status, job, body = run_job(base, token, dataset, question)
    return status, (body if status != "rejected" else job)


def show(title: str, value: object) -> None:
    print(f"   {title}: {json.dumps(value, default=str)[:600]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    base = parser.parse_args().base_url.rstrip("/")
    stamp = int(time.time())

    print("1-3. Authenticate and upload sample_data/sales.csv and customers.csv")
    owner = login(base, f"workflow-owner-{stamp}@example.com")
    sales = upload_csv(base, owner, SAMPLES / "sales.csv")
    customers = upload_csv(base, owner, SAMPLES / "customers.csv")
    print(f"   sales={sales}  customers={customers}")

    print('4-9. Job: "total revenue by category" on sales')
    status, body = ask(base, owner, sales, "total revenue by category")
    check("job succeeded", status == "succeeded" and body.get("status") == "succeeded", status)
    if status == "succeeded":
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

    print('   Job: "monthly revenue trend" on sales')
    status, body = ask(base, owner, sales, "monthly revenue trend")
    check("24 months as a line chart", status == "succeeded"
          and body["analysis_result"]["row_count"] == 24
          and body["visualization_spec"]["chart_type"] == "line", status)

    print("10. Rejections")
    status, body = ask(base, owner, sales, "which region should we expand into?")
    code = body.get("code")
    check("unsupported question -> job failed UNSUPPORTED_REQUEST",
          status == "failed" and code == "UNSUPPORTED_REQUEST", f"{status} {code}")

    status, body = ask(base, owner, customers, "total revenue by category")
    # INVALID_ANALYSIS_PLAN with one attempt; PLANNING_ATTEMPTS_EXHAUSTED after repair rounds.
    check("sales plan on customers data -> job failed, rejected by the validator",
          status == "failed" and body.get("code") in {"INVALID_ANALYSIS_PLAN", "PLANNING_ATTEMPTS_EXHAUSTED"},
          f"{status} {body.get('code')}")
    if body.get("steps"):
        show("issues", body["issues"])
        nodes = [s["node"] for s in body["steps"]]
        print("   nodes:", " -> ".join(nodes))
        check("the executor was never reached", "analysis_executor" not in nodes)

    print("11. Another user's dataset")
    intruder = login(base, f"workflow-intruder-{stamp}@example.com")
    status, body = ask(base, intruder, sales, "total revenue by category")
    check("submission rejected: 404 DATASET_NOT_FOUND",
          status == "rejected" and body["error"]["code"] == "DATASET_NOT_FOUND", status)

    print("\nRESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
