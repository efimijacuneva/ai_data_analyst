import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { Job, JobResult } from "../api/types";
import { FAST_INTERVAL_MS } from "../hooks/useJobPolling";
import { ANALYSIS_RESULT, job, succeededResult } from "../test/fixtures";
import { apiError, ME, mockApi, renderApp } from "../test/helpers";
import { RESULT_UNAVAILABLE_MESSAGE } from "../utils/errors";

/** GET /jobs/j-1 answers the given jobs in order (the last one repeats). */
function sequence(jobs: Job[]) {
  let index = 0;
  return () => {
    const current = jobs[Math.min(index, jobs.length - 1)] as Job;
    index += 1;
    return { status: 200, body: current };
  };
}

async function tick(ms = FAST_INTERVAL_MS + 50) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("job page", () => {
  it("polls until the job finishes, then shows the result and stops polling", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { calls } = mockApi({
      ...ME,
      "GET /jobs/j-1": sequence([
        job({ status: "queued" }),
        job({ status: "running", started_at: "2026-09-27T10:00:01Z" }),
        job({ status: "succeeded", result_available: true, completed_at: "2026-09-27T10:00:05Z" }),
      ]),
      "GET /jobs/j-1/result": { status: 200, body: succeededResult() },
    });
    renderApp("/jobs/j-1");

    expect(await screen.findByText("Waiting for a worker…")).toBeInTheDocument();
    await tick();
    expect(await screen.findByText("Working on your question…")).toBeInTheDocument();
    await tick();

    expect(await screen.findByText("“total revenue by category”")).toBeInTheDocument();
    const polls = () => calls.filter((call) => call.path === "/jobs/j-1").length;
    expect(polls()).toBe(3);
    await tick(20_000);
    expect(polls()).toBe(3); // no polling after a terminal state
  });

  it("renders the narrative, key numbers, chart, table and how it was computed", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ status: "succeeded", result_available: true }) },
      "GET /jobs/j-1/result": { status: 200, body: succeededResult() },
    });
    const { container } = renderApp("/jobs/j-1");

    expect(await screen.findByText("Electronics generated the most revenue.")).toBeInTheDocument();
    expect(screen.getByText("grounded in the computed result")).toBeInTheDocument();
    expect(screen.getByText("Highest sum of revenue")).toBeInTheDocument();
    expect(screen.getByText("sum of revenue by product_category")).toBeInTheDocument();
    expect(container.querySelector(".recharts-wrapper")).not.toBeNull();
    const table = screen.getByRole("table", { name: "2 rows" });
    expect(within(table).getByText("234,820.04")).toBeInTheDocument();
    expect(screen.getByText("Validated plan")).toBeInTheDocument();
    expect(screen.getByText(/Executed SQL/)).toBeInTheDocument();
  });

  it("shows engine-computed percentages with a % sign", async () => {
    const base = ANALYSIS_RESULT.analysis_result!;
    const shares: JobResult = succeededResult({
      ...ANALYSIS_RESULT,
      visualization_spec: null,
      analysis_result: {
        ...base,
        columns: [...base.columns, { name: "revenue_share", type: "float", unit: "percent" }],
        rows: [
          ["Electronics", 234820.04, 61.2134],
          ["Clothing", 148796.35, 38.7866],
        ],
      },
      report_data: {
        ...ANALYSIS_RESULT.report_data!,
        key_metrics: [
          {
            label: "Highest share of total sum of revenue (%)",
            value: 61.2134,
            field: "revenue_share",
            group: { product_category: "Electronics" },
          },
          { label: "Highest sum of revenue", value: 234820.04, field: "revenue", group: null },
        ],
      },
    });
    mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ status: "succeeded", result_available: true }) },
      "GET /jobs/j-1/result": { status: 200, body: shares },
    });

    renderApp("/jobs/j-1");

    const table = await screen.findByRole("table", { name: "2 rows" });
    expect(within(table).getByText("61.21%")).toBeInTheDocument();
    expect(within(table).getByText("38.79%")).toBeInTheDocument();
    expect(within(table).getByText("234,820.04")).toBeInTheDocument(); // no unit: unchanged
    const metrics = screen.getByRole("region", { name: "Key numbers" });
    expect(within(metrics).getByText("61.21%")).toBeInTheDocument();
    expect(within(metrics).getByText("234,820.04")).toBeInTheDocument();
  });

  it("renders ML results with metrics and backend chart specs", async () => {
    const mlResult: JobResult = succeededResult({
      ...ANALYSIS_RESULT,
      route: "ml",
      analysis_plan: null,
      analysis_result: null,
      visualization_spec: null,
      ml_plan: { task_type: "classification", target_column: "churned" },
      ml_result: {
        model_id: "m-1",
        dataset_id: "d-1",
        version_id: "v-1",
        version_number: 1,
        plan: {},
        evaluation: (await import("../test/fixtures")).MODEL.evaluation,
        tracking: { experiment_id: "1", run_id: "run-abc" },
        duration_ms: 1000,
        created_at: "2026-09-27T10:00:00Z",
      },
      ml_visualizations: [
        {
          name: "confusion_matrix",
          spec: {
            chart_type: "heatmap",
            title: "Confusion matrix",
            x: "predicted",
            y: ["count"],
            series: "actual",
            sort: null,
            limit: null,
            rationale: "actual vs predicted",
          },
          columns: [
            { name: "actual", type: "string" },
            { name: "predicted", type: "string" },
            { name: "count", type: "integer" },
          ],
          rows: [
            ["No", "No", 100],
            ["No", "Yes", 5],
          ],
        },
      ],
    });
    mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ job_type: "ml", status: "succeeded" }) },
      "GET /jobs/j-1/result": { status: 200, body: mlResult },
    });

    renderApp("/jobs/j-1");

    expect(await screen.findByRole("heading", { name: "Model" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the model" })).toHaveAttribute(
      "href",
      "/models/m-1",
    );
    expect(screen.getByText("Selected model (test)")).toBeInTheDocument();
    expect(screen.getByText("Confusion matrix")).toBeInTheDocument();
    expect(screen.getByText(/MLflow run run-abc/)).toBeInTheDocument();
  });

  it("shows the failure reason and the issues of a failed job", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({ status: "failed", error_code: "PLANNING_ATTEMPTS_EXHAUSTED" }),
      },
      "GET /jobs/j-1/result": {
        status: 200,
        body: {
          job: job({ status: "failed" }),
          outcome: {
            result: null,
            failure: {
              workflow_id: "w-1",
              status: "validation_failed",
              kind: "validation",
              code: "PLANNING_ATTEMPTS_EXHAUSTED",
              message: "No valid analysis plan could be produced.",
              node: "analysis_validator",
              issues: [
                {
                  path: "group_by[0].column",
                  code: "unknown_column",
                  message: "Unknown column 'region'.",
                },
              ],
              analysis_plan: { group_by: [{ column: "region" }] },
              ml_plan: null,
              steps: [],
              llm_calls: [],
            },
          },
        },
      },
    });

    renderApp("/jobs/j-1");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("No valid plan could be made for this dataset");
    expect(alert).toHaveTextContent("Unknown column 'region'.");
    expect(alert).toHaveTextContent("Analysis validator");
  });

  it("names an unusable model answer, not an invalid plan", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({ status: "failed", error_code: "LLM_SCHEMA_MISMATCH" }),
      },
      "GET /jobs/j-1/result": {
        status: 200,
        body: {
          job: job({ status: "failed" }),
          outcome: {
            result: null,
            failure: {
              workflow_id: "w-1",
              status: "validation_failed",
              kind: "validation",
              code: "LLM_SCHEMA_MISMATCH",
              message: "The language model's analysis plan did not match the required structure.",
              node: "analysis_planner",
              issues: [
                {
                  path: "plan.limit",
                  code: "int_type",
                  message: "Input should be a valid integer",
                },
              ],
              analysis_plan: null,
              ml_plan: null,
              steps: [],
              llm_calls: [],
            },
          },
        },
      },
    });

    renderApp("/jobs/j-1");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The language model's answer could not be used");
    expect(alert).toHaveTextContent("did not match the required structure");
    expect(alert).not.toHaveTextContent("No valid plan could be made");
  });

  it("explains a job that ended without a result", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({
          status: "failed",
          error_code: "JOB_WORKER_LOST",
          error_message: "The worker running the job stopped before the job finished.",
        }),
      },
      "GET /jobs/j-1/result": {
        status: 200,
        body: { job: job({ status: "failed" }), outcome: null },
      },
    });

    renderApp("/jobs/j-1");

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The worker running the job stopped",
    );
  });

  it("handles an unavailable or corrupt stored result without showing its contents", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ status: "succeeded" }) },
      "GET /jobs/j-1/result": apiError(
        503,
        "JOB_RESULT_UNAVAILABLE",
        "The job's stored result could not be read.",
      ),
    });

    renderApp("/jobs/j-1");

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(RESULT_UNAVAILABLE_MESSAGE);
    expect(alert).toHaveTextContent("Reference: req-123");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("shows a job the user cannot access as not found", async () => {
    mockApi({ ...ME, "GET /jobs/j-1": apiError(404, "JOB_NOT_FOUND", "Job not found.") });

    renderApp("/jobs/j-1");

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "does not exist or you do not have access",
    );
  });

  it("downloads the result as a Markdown report from above the result", async () => {
    const createObjectURL = vi.fn<(blob: Blob) => string>(() => "blob:report");
    Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() });
    const saved: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      saved.push(this.download);
    });
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({ status: "succeeded", completed_at: "2026-09-27T10:00:05Z" }),
      },
      "GET /jobs/j-1/result": { status: 200, body: succeededResult() },
    });

    try {
      renderApp("/jobs/j-1");
      await userEvent.click(await screen.findByRole("button", { name: "Download report (.md)" }));

      expect(saved).toEqual(["analysis-report-sales-2026-09-27.md"]);
      const blob = createObjectURL.mock.calls[0]?.[0] as Blob;
      expect(blob.type).toBe("text/markdown;charset=utf-8");
      const text = new TextDecoder("utf-8").decode(await blob.arrayBuffer());
      expect(text).toContain("**Question:** total revenue by category");
      expect(text).toContain("*Grounded: every number in this summary was checked");
      expect(text).toContain("| Electronics | 234,820.04 |");
    } finally {
      click.mockRestore();
      Reflect.deleteProperty(URL, "createObjectURL");
      Reflect.deleteProperty(URL, "revokeObjectURL");
    }
  });

  it("offers no report for a failed or cancelled job", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ status: "cancelled" }) },
      "GET /jobs/j-1/result": {
        status: 200,
        body: { job: job({ status: "cancelled" }), outcome: null },
      },
      "GET /jobs/j-2": { status: 200, body: job({ id: "j-2", status: "failed" }) },
      "GET /jobs/j-2/result": {
        status: 200,
        body: {
          job: job({ id: "j-2", status: "failed" }),
          outcome: {
            result: null,
            failure: {
              workflow_id: "w-1",
              status: "planning_failed",
              kind: "planning",
              code: "UNSUPPORTED_REQUEST",
              message: "Forecasting is not supported.",
              node: "orchestrator",
              issues: [],
              analysis_plan: null,
              ml_plan: null,
              steps: [],
              llm_calls: [],
            },
          },
        },
      },
    });

    const cancelled = renderApp("/jobs/j-1");
    expect(await screen.findByText(/This job was cancelled/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Download report/ })).toBeNull();
    cancelled.unmount();

    renderApp("/jobs/j-2");
    expect(await screen.findByText("Forecasting is not supported.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Download report/ })).toBeNull();
  });

  it("shows a cancelled job without a result", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({ status: "cancelled", error_code: "JOB_CANCELLED" }),
      },
      "GET /jobs/j-1/result": {
        status: 200,
        body: { job: job({ status: "cancelled" }), outcome: null },
      },
    });

    renderApp("/jobs/j-1");

    expect(await screen.findByText(/This job was cancelled before it started/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
  });
});

describe("cancellation", () => {
  it("cancels a queued job at once", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /jobs/j-1": { status: 200, body: job({ status: "queued" }) },
      "POST /jobs/j-1/cancel": {
        status: 200,
        body: job({
          status: "cancelled",
          cancellation_requested: true,
          error_code: "JOB_CANCELLED",
        }),
      },
      "GET /jobs/j-1/result": {
        status: 200,
        body: { job: job({ status: "cancelled" }), outcome: null },
      },
    });
    renderApp("/jobs/j-1");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Cancel job" }));

    expect(await screen.findByText(/This job was cancelled/)).toBeInTheDocument();
    expect(calls.filter((call) => call.method === "POST")).toHaveLength(1);
  });

  it("reports a running job's cancellation as requested, not done, until the backend says so", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const running = job({ status: "running", started_at: "2026-09-27T10:00:01Z" });
    const flagged = { ...running, cancellation_requested: true };
    const states = [
      running,
      flagged,
      flagged,
      { ...flagged, status: "cancelled" as const, completed_at: "2026-09-27T10:00:09Z" },
    ];
    mockApi({
      ...ME,
      "GET /jobs/j-1": sequence(states),
      "POST /jobs/j-1/cancel": { status: 202, body: flagged },
      "GET /jobs/j-1/result": { status: 200, body: { job: states[3], outcome: null } },
    });
    renderApp("/jobs/j-1");
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

    await user.click(await screen.findByRole("button", { name: "Cancel job" }));

    expect(
      await screen.findByText(/Cancellation requested. The job stops before its next step/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancellation requested" })).toBeDisabled();
    expect(screen.getByText("Running")).toBeInTheDocument();
    await tick();
    await tick();
    expect(await screen.findByText(/This job was cancelled/)).toBeInTheDocument();
  });

  it("explains when a job finished before it could be cancelled", async () => {
    mockApi({
      ...ME,
      "GET /jobs/j-1": {
        status: 200,
        body: job({ status: "running", started_at: "2026-09-27T10:00:01Z" }),
      },
      "POST /jobs/j-1/cancel": apiError(
        409,
        "JOB_NOT_CANCELLABLE",
        "The job has already finished and cannot be cancelled.",
      ),
    });
    renderApp("/jobs/j-1");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Cancel job" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "already finished and cannot be cancelled",
    );
  });
});
