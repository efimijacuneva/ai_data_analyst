import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import { uploadDataset } from "../api/endpoints";
import { DATASET, DATASET_DETAIL, VERSION, job, page } from "../test/fixtures";
import { apiError, ME, mockApi, renderApp } from "../test/helpers";

// Uploads go through XMLHttpRequest (for progress); the rest of the API is served by mockApi.
vi.mock("../api/endpoints", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/endpoints")>()),
  uploadDataset: vi.fn(),
}));

describe("datasets", () => {
  it("lists datasets with their shape", async () => {
    mockApi({ ...ME, "GET /datasets": { status: 200, body: page([DATASET]) } });

    renderApp("/datasets");

    const row = (await screen.findByRole("link", { name: "sales" })).closest("tr") as HTMLElement;
    expect(within(row).getByText("1,000")).toBeInTheDocument();
    expect(within(row).getByText("Orders 2024-2025")).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    mockApi({ ...ME, "GET /datasets": { status: 200, body: page([]) } });

    renderApp("/datasets");

    expect(await screen.findByText("No datasets yet")).toBeInTheDocument();
  });

  it("uploads a file with progress, then opens the new dataset", async () => {
    mockApi({
      ...ME,
      "GET /datasets": { status: 200, body: page([]) },
      "GET /datasets/d-1": { status: 200, body: DATASET_DETAIL },
      "GET /jobs?limit=10&offset=0&dataset_id=d-1": { status: 200, body: page([]) },
    });
    const upload = vi.mocked(uploadDataset).mockImplementation(async (_file, options) => {
      options?.onProgress?.(0.5);
      return { dataset: DATASET, version: VERSION };
    });
    renderApp("/datasets");
    const user = userEvent.setup();
    const file = new File(["a,b\n1,2\n"], "sales.csv", { type: "text/csv" });

    await user.upload(await screen.findByLabelText("File"), file);
    await user.type(screen.getByLabelText(/^Name/), "Q3 sales");
    await user.click(screen.getByRole("button", { name: "Upload" }));

    expect(await screen.findByRole("heading", { name: "sales" })).toBeInTheDocument();
    expect(upload).toHaveBeenCalledTimes(1);
    expect(upload.mock.calls[0]?.[0]).toBe(file);
    expect(upload.mock.calls[0]?.[1]).toMatchObject({ name: "Q3 sales" });
  });

  it("explains a rejected upload", async () => {
    mockApi({ ...ME, "GET /datasets": { status: 200, body: page([]) } });
    vi.mocked(uploadDataset).mockRejectedValue(
      new ApiError(415, {
        code: "UNSUPPORTED_FILE_TYPE",
        message: "Only CSV and XLSX files are supported.",
      }),
    );
    renderApp("/datasets");
    const user = userEvent.setup();

    await user.upload(
      await screen.findByLabelText("File"),
      new File(["x"], "x.csv", { type: "text/csv" }),
    );
    await user.click(screen.getByRole("button", { name: "Upload" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Only CSV and XLSX files are supported.",
    );
  });

  it("shows the version profile", async () => {
    mockApi({
      ...ME,
      "GET /datasets/d-1": { status: 200, body: DATASET_DETAIL },
      "GET /jobs?limit=10&offset=0&dataset_id=d-1": { status: 200, body: page([]) },
    });

    renderApp("/datasets/d-1");

    const profile = await screen.findByRole("table", { name: "Column profile" });
    expect(within(profile).getByText("product_category")).toBeInTheDocument();
    expect(within(profile).getByText("Electronics (300)")).toBeInTheDocument();
    expect(within(profile).getByText("target?")).toBeInTheDocument();
    expect(screen.getByText("Column revenue has missing values.")).toBeInTheDocument();
  });

  it("does not reveal whether another user's dataset exists", async () => {
    mockApi({
      ...ME,
      "GET /datasets/other": apiError(404, "DATASET_NOT_FOUND", "Dataset not found."),
      "GET /jobs?limit=10&offset=0&dataset_id=other": { status: 200, body: page([]) },
    });

    renderApp("/datasets/other");

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "does not exist or you do not have access",
    );
  });
});

describe("asking a question", () => {
  function setup() {
    return mockApi({
      ...ME,
      "GET /datasets/d-1": { status: 200, body: DATASET_DETAIL },
      "GET /jobs?limit=10&offset=0&dataset_id=d-1": { status: 200, body: page([]) },
      "POST /datasets/d-1/jobs": { status: 202, body: job({ job_type: "ml" }) },
      "GET /jobs/j-1": {
        status: 200,
        body: job({ job_type: "ml", status: "running", started_at: "2026-09-27T10:00:01Z" }),
      },
    });
  }

  it("submits the question once, as the chosen job type, and opens the job", async () => {
    const { calls } = setup();
    renderApp("/datasets/d-1");
    const user = userEvent.setup();

    await user.click(await screen.findByLabelText(/Predict/));
    await user.type(screen.getByLabelText("Question"), "which customers will churn next month?");
    const run = screen.getByRole("button", { name: "Run" });
    await user.dblClick(run);

    expect(await screen.findByRole("heading", { name: /Prediction job/ })).toBeInTheDocument();
    const posts = calls.filter((call) => call.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0]?.body).toEqual({
      job_type: "ml",
      question: "which customers will churn next month?",
      version_id: "v-1",
    });
  });

  it("shows why a submission was refused", async () => {
    const { calls } = mockApi({
      ...ME,
      "GET /datasets/d-1": { status: 200, body: DATASET_DETAIL },
      "GET /jobs?limit=10&offset=0&dataset_id=d-1": { status: 200, body: page([]) },
      "POST /datasets/d-1/jobs": apiError(
        503,
        "ML_UNAVAILABLE",
        "The ML workflow is not configured on this server.",
      ),
    });
    renderApp("/datasets/d-1");
    const user = userEvent.setup();

    await user.click(await screen.findByLabelText(/Predict/));
    await user.click(screen.getByRole("button", { name: "predict churn" }));
    await user.click(screen.getByRole("button", { name: "Run" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The ML workflow is not configured on this server.",
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    expect(calls.filter((call) => call.method === "POST")).toHaveLength(1);
  });
});
