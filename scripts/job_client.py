"""Background-job helpers for the smoke scripts (standard library only).

A question is submitted as a job (202, returns at once), a worker runs it, and the client
polls the job until it is finished, then reads the result:

    status, job, body = run_job(base, token, dataset_id, "total revenue by category")

``status`` is the job status ("succeeded", "failed", "cancelled"), or "rejected" when the
submission itself was refused (``job`` is then the error response). ``body`` is the
workflow result on success, or the failure details (code, message, node, issues, steps).
"""

import time
from typing import Any

from smoke_analysis_engine import call

TERMINAL = {"succeeded", "failed", "cancelled"}


def submit(
    base: str, token: str, dataset: str, question: str, job_type: str = "analysis"
) -> tuple[int, dict[str, Any]]:
    return call(
        base, "POST", f"/api/v1/datasets/{dataset}/jobs", token,
        {"job_type": job_type, "question": question},
    )


def wait(base: str, token: str, job_id: str, timeout: float = 600) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status, job = call(base, "GET", f"/api/v1/jobs/{job_id}", token)
        if status != 200:
            raise RuntimeError(f"GET /jobs/{job_id} -> {status}")
        if job["status"] in TERMINAL:
            return job
        if time.monotonic() > deadline:
            raise TimeoutError(f"job {job_id} still {job['status']} after {timeout}s")
        time.sleep(0.5)


def run_job(
    base: str, token: str, dataset: str, question: str, job_type: str = "analysis",
    timeout: float = 600,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    status, job = submit(base, token, dataset, question, job_type)
    if status != 202:
        return "rejected", job, {}
    job = wait(base, token, job["id"], timeout)
    _, result = call(base, "GET", f"/api/v1/jobs/{job['id']}/result", token)
    outcome = result.get("outcome") or {}
    return job["status"], job, outcome.get("result") or outcome.get("failure") or {}
