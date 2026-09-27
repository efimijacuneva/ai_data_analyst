"""Smoke test for background jobs against the running stack (no API key needed).

Standard library only (Python 3.10+). Needs api, redis and worker (docker compose up -d):

    python scripts/smoke_jobs.py --base-url http://localhost:8000

1. submits several jobs (ML and analysis) back to back: every submission returns 202 at
   once, while the worker (CELERY_WORKER_CONCURRENCY at a time) runs them
2. shows jobs coexisting in the queue (queued / running at the same moment)
3. waits for all of them and checks the lifecycle timestamps and the results
4. cancels a queued job (it never runs) and a running job (it stops at its next step)
5. checks that another user can neither see nor cancel the jobs

Exit code 0 means every check passed.
"""

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

from job_client import submit, wait
from smoke_analysis_engine import call, check, failures, login, upload_csv

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    base = parser.parse_args().base_url.rstrip("/")
    stamp = int(time.time())

    print("0. Authenticate and upload sample data")
    owner = login(base, f"jobs-owner-{stamp}@example.com")
    sales = upload_csv(base, owner, SAMPLES / "sales.csv")
    churn = upload_csv(base, owner, SAMPLES / "churn.csv")

    print("1. Submit jobs back to back (the API only stores and queues them)")
    requests = [
        (churn, "predict churn", "ml"),
        (churn, "predict churn", "ml"),
        (sales, "total revenue by category", "analysis"),
        (sales, "monthly revenue trend", "analysis"),
        (churn, "churned customers by contract", "analysis"),
    ]
    jobs, latencies = [], []
    for dataset, question, job_type in requests:
        started = time.perf_counter()
        status, job = submit(base, owner, dataset, question, job_type)
        latencies.append(time.perf_counter() - started)
        check(f"202 queued: {job_type} {question!r}", status == 202 and job["status"] == "queued",
              f"{status} {job.get('status')}")
        jobs.append(job)
    print(f"   submission latency: max {max(latencies) * 1000:.0f} ms")
    check("every submission returned in under 2 s", max(latencies) < 2)

    print("2. Jobs coexist in the queue")
    _, listed = call(base, "GET", "/api/v1/jobs?limit=100", owner)
    states = Counter(item["status"] for item in listed["items"])
    print(f"   right after submission: {dict(states)}")
    check("some jobs are still waiting or running", states["queued"] + states["running"] > 0)

    print("4a. Cancel a job that is still queued")
    _, queued_job = submit(base, owner, sales, "average order value", "analysis")
    status, cancelled = call(base, "POST", f"/api/v1/jobs/{queued_job['id']}/cancel", owner)
    print(f"   cancel -> {status} {cancelled.get('status')}")
    check("queued job cancelled at once (200) or flagged if already running (202)",
          status in (200, 202) and cancelled["cancellation_requested"], str(status))

    print("3. Wait for every job; check lifecycles and results")
    for job in jobs:
        final = wait(base, owner, job["id"])
        print(f"   {final['job_type']:<8} {final['status']:<9} retries={final['retry_count']} "
              f"created={final['created_at'][11:19]} started={(final['started_at'] or '')[11:19]} "
              f"completed={final['completed_at'][11:19]}")
        check("succeeded", final["status"] == "succeeded", str(final.get("error_code")))
        check("created <= started <= completed",
              final["created_at"] <= final["started_at"] <= final["completed_at"])
        status, result = call(base, "GET", f"/api/v1/jobs/{job['id']}/result", owner)
        outcome = (result or {}).get("outcome") or {}
        check("result available", status == 200 and outcome.get("result") is not None, str(status))
        if final["job_type"] == "ml":
            check("ml job carries its MLflow run id", bool(final["mlflow_run_id"]))
    final = wait(base, owner, queued_job["id"])
    check("the cancelled job never reports success", final["status"] == "cancelled", final["status"])
    status, result = call(base, "GET", f"/api/v1/jobs/{queued_job['id']}/result", owner)
    check("a cancelled job has no result", status == 200 and not (result.get("outcome") or {}).get("result"))

    print("4b. Cancel a running job (cooperative: stops before its next workflow step)")
    _, running = submit(base, owner, churn, "predict churn", "ml")
    for _ in range(100):
        _, current = call(base, "GET", f"/api/v1/jobs/{running['id']}", owner)
        if current["status"] != "queued":
            break
        time.sleep(0.1)
    status, flagged = call(base, "POST", f"/api/v1/jobs/{running['id']}/cancel", owner)
    print(f"   cancel while {current['status']} -> {status}")
    final = wait(base, owner, running["id"])
    print(f"   final: {final['status']} {final.get('error_code')}")
    check("a running job flagged for cancellation ends cancelled (or finished first: 409)",
          (status in (200, 202) and final["status"] == "cancelled")
          or (status == 409 and final["status"] == "succeeded"), f"{status} {final['status']}")

    print("5. Another user")
    intruder = login(base, f"jobs-intruder-{stamp}@example.com")
    status, body = call(base, "GET", f"/api/v1/jobs/{jobs[0]['id']}", intruder)
    check("cannot read another user's job (404)", status == 404, str(status))
    status, body = call(base, "POST", f"/api/v1/jobs/{jobs[0]['id']}/cancel", intruder)
    check("cannot cancel another user's job (404)", status == 404, str(status))
    status, body = call(base, "GET", "/api/v1/jobs", intruder)
    check("sees no jobs", status == 200 and body["total"] == 0, str(status))

    print("\nRESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
