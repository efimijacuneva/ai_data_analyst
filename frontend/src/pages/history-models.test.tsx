import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { DATASET, MODEL, job, page } from "../test/fixtures";
import { apiError, ME, mockApi, renderApp } from "../test/helpers";

describe("job history", () => {
  it("lists jobs with dataset names, status and actions", async () => {
    mockApi({
      ...ME,
      "GET /datasets": { status: 200, body: page([DATASET]) },
      "GET /jobs?limit=20&offset=0": {
        status: 200,
        body: page([
          job({ id: "j-2", status: "succeeded", completed_at: "2026-09-27T10:05:00Z" }),
          job({ id: "j-3", status: "failed", error_code: "UNSUPPORTED_REQUEST" }),
        ]),
      },
    });

    renderApp("/jobs");

    const rows = await screen.findAllByRole("row");
    expect(within(rows[1] as HTMLElement).getByText("Succeeded")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByRole("link", { name: "sales" })).toBeInTheDocument();
    expect(within(rows[2] as HTMLElement).getByText("Unsupported request")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull(); // finished jobs
  });

  it("filters by status", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /datasets": { status: 200, body: page([]) },
      "GET /jobs?limit=20&offset=0": { status: 200, body: page([]) },
      "GET /jobs?limit=20&offset=0&status=failed": { status: 200, body: page([]) },
    });
    renderApp("/jobs");
    const user = userEvent.setup();

    await user.selectOptions(await screen.findByLabelText("Status"), "failed");

    await waitFor(() =>
      expect(calls.some((call) => call.path.endsWith("status=failed"))).toBe(true),
    );
  });

  it("cancels an active job from the list", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /datasets": { status: 200, body: page([DATASET]) },
      "GET /jobs?limit=20&offset=0": { status: 200, body: page([job({ status: "queued" })]) },
      "POST /jobs/j-1/cancel": { status: 200, body: job({ status: "cancelled" }) },
    });
    renderApp("/jobs");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(calls.filter((call) => call.method === "POST")).toHaveLength(1));
  });
});

describe("models", () => {
  it("lists trained models with their test metric", async () => {
    mockApi({ ...ME, "GET /models?limit=50&offset=0": { status: 200, body: page([MODEL]) } });

    renderApp("/models");

    expect(await screen.findByText("Random forest classifier")).toBeInTheDocument();
    expect(screen.getByText("f1_macro 0.81")).toBeInTheDocument();
  });

  it("shows metrics and charts, and predicts with correctly typed values", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /models/m-1": { status: 200, body: MODEL },
      "POST /models/m-1/predictions": {
        status: 200,
        body: {
          model_id: "m-1",
          task_type: "classification",
          target_column: "churned",
          model_family: "random_forest_classifier",
          predictions: [{ prediction: "Yes", probabilities: { No: 0.3, Yes: 0.7 } }],
        },
      },
    });
    renderApp("/models/m-1");
    const user = userEvent.setup();

    expect(await screen.findByText("Confusion matrix (test split)")).toBeInTheDocument();
    expect(
      screen.getByText("Feature importance (permutation, validation split)"),
    ).toBeInTheDocument();
    await user.type(screen.getByLabelText(/tenure_months/), "12");
    await user.type(screen.getByLabelText(/^plan/), "Premium");
    await user.selectOptions(screen.getByLabelText(/has_streaming/), "true");
    await user.click(screen.getByRole("button", { name: "Predict" }));

    expect(await screen.findByText("Yes: 70.0%")).toBeInTheDocument();
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({
      rows: [{ tenure_months: 12, plan: "Premium", has_streaming: true }],
    });
  });

  it("sends unknown values as null and shows the backend's validation message", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /models/m-1": { status: 200, body: MODEL },
      "POST /models/m-1/predictions": apiError(
        422,
        "INVALID_PREDICTION_INPUT",
        "Rows do not match the model's features.",
      ),
    });
    renderApp("/models/m-1");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Predict" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Rows do not match the model's features.",
    );
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({
      rows: [{ tenure_months: null, plan: null, has_streaming: null }],
    });
  });
});
