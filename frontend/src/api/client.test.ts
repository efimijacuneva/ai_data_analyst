import { describe, expect, it, vi } from "vitest";

import { getToken, loadSession, saveSession } from "../auth/tokenStore";
import { apiError, mockApi } from "../test/helpers";
import { RESULT_UNAVAILABLE_MESSAGE, toUserError } from "../utils/errors";
import { ApiError, NETWORK_ERROR, request } from "./client";
import { cancelJob, submitJob } from "./endpoints";

describe("request", () => {
  it("sends the bearer token and parses JSON", async () => {
    saveSession("secret-token", 1800);
    const { calls } = mockApi({ "GET /auth/me": { status: 200, body: { id: "u" } } });

    const response = await request<{ id: string }>("/auth/me");

    expect(response).toEqual({ status: 200, data: { id: "u" } });
    expect(calls[0]?.authorization).toBe("Bearer secret-token");
  });

  it("turns the backend error envelope into an ApiError", async () => {
    mockApi({ "GET /jobs/x": apiError(404, "JOB_NOT_FOUND", "Job not found.") });

    const error = await request("/jobs/x").catch((reason: unknown) => reason);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 404, code: "JOB_NOT_FOUND", requestId: "req-123" });
  });

  it("never surfaces a non-JSON error body", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>Traceback: secret</html>", { status: 502 })),
    );

    const error = (await request("/x").catch((reason: unknown) => reason)) as ApiError;

    expect(error.status).toBe(502);
    expect(error.message).not.toContain("Traceback");
    expect(toUserError(error).message).not.toContain("secret");
  });

  it("reports an unreachable server as a network error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    );

    const error = (await request("/x").catch((reason: unknown) => reason)) as ApiError;

    expect(error.code).toBe(NETWORK_ERROR);
    expect(toUserError(error).title).toBe("Connection problem");
  });

  it("ends the session on 401 (expired or revoked token)", async () => {
    saveSession("old-token", 1800);
    mockApi({ "GET /datasets": apiError(401, "UNAUTHORIZED", "Not authenticated.") });

    await request("/datasets").catch(() => undefined);

    expect(getToken()).toBeNull();
    expect(window.sessionStorage.getItem("ada.session")).toBeNull();
  });

  it("sends only the job type, the question and the version when submitting", async () => {
    const { calls } = mockApi({ "POST /datasets/d-1/jobs": { status: 202, body: { id: "j" } } });

    await submitJob("d-1", "ml", "predict churn", "v-1");

    expect(calls[0]?.body).toEqual({
      job_type: "ml",
      question: "predict churn",
      version_id: "v-1",
    });
  });

  it("distinguishes an immediate cancellation from a request", async () => {
    mockApi({
      "POST /jobs/a/cancel": { status: 200, body: { id: "a", status: "cancelled" } },
      "POST /jobs/b/cancel": { status: 202, body: { id: "b", status: "running" } },
    });

    expect((await cancelJob("a")).accepted).toBe(false);
    expect((await cancelJob("b")).accepted).toBe(true);
  });
});

describe("tokenStore", () => {
  it("keeps the session in sessionStorage only, and drops it when expired", () => {
    saveSession("t", 1800);
    expect(window.sessionStorage.getItem("ada.session")).toContain('"token":"t"');
    expect(window.localStorage.length).toBe(0);

    saveSession("t", -1);
    expect(loadSession()).toBeNull();
  });
});

describe("toUserError", () => {
  it.each([
    [
      apiError(503, "JOB_RESULT_UNAVAILABLE", "raw storage detail"),
      "Result unavailable",
      RESULT_UNAVAILABLE_MESSAGE,
    ],
    [
      apiError(401, "INVALID_CREDENTIALS", "x"),
      "Login failed",
      "The email or password is incorrect.",
    ],
    [
      apiError(401, "UNAUTHORIZED", "x"),
      "Session ended",
      "Your session has ended. Please log in again.",
    ],
    [
      apiError(404, "DATASET_NOT_FOUND", "x"),
      "Not found",
      "This item does not exist or you do not have access to it.",
    ],
    [
      apiError(409, "JOB_NOT_CANCELLABLE", "The job has already finished."),
      "Not possible right now",
      "The job has already finished.",
    ],
    [
      apiError(429, "RATE_LIMITED", "Too many requests. Try again later.", {
        retry_after_seconds: 1800,
      }),
      "Too many requests",
      "Too many requests. Try again later. You can try again in about 30 minutes.",
    ],
    [
      apiError(429, "TOO_MANY_LOGIN_ATTEMPTS", "Too many failed login attempts. Try again later.", {
        retry_after_seconds: 45,
      }),
      "Too many login attempts",
      "Too many failed login attempts. Try again later. You can try again in about 45 seconds.",
    ],
    [
      apiError(
        429,
        "LLM_USAGE_LIMIT_EXCEEDED",
        "This account has reached its daily limit of language model requests. Try again tomorrow (UTC).",
      ),
      "Daily limit reached",
      "This account has reached its daily limit of language model requests. Try again tomorrow (UTC).",
    ],
    [
      apiError(429, "TOO_MANY_ACTIVE_JOBS", "Too many of your jobs are queued or running.", {
        max_active_jobs: 5,
      }),
      "Too many jobs in progress",
      "Too many of your jobs are queued or running.",
    ],
    [apiError(429, "RATE_LIMITED", ""), "Too many requests", "Please wait a moment and try again."],
    [
      apiError(
        503,
        "SERVER_BUSY",
        "The server is busy with other large operations. Try again shortly.",
        { operation: "training", retry_after_seconds: 10 },
      ),
      "Server busy",
      "The server is busy with other large operations. Try again shortly. You can try again in about 10 seconds.",
    ],
    [
      apiError(500, "INTERNAL_ERROR", "stack trace here"),
      "Server error",
      "Something went wrong on our side. Please try again later.",
    ],
  ])("maps %j", (reply, title, message) => {
    const body = (reply.body as { error: { code: string; message: string; request_id: string } })
      .error;
    const error = new ApiError(reply.status, body);

    expect(toUserError(error)).toMatchObject({ title, message });
  });

  it("lists validation problems without echoing input", () => {
    const error = new ApiError(422, {
      code: "VALIDATION_ERROR",
      message: "Request validation failed.",
      details: [
        { loc: ["body", "question"], msg: "String should have at least 1 character", type: "x" },
      ],
    });

    expect(toUserError(error).details).toEqual([
      "question: String should have at least 1 character",
    ]);
  });

  it("does not expose unexpected exceptions", () => {
    expect(toUserError(new Error("internal detail")).message).not.toContain("internal detail");
  });
});
