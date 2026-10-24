// Turns any thrown value into a message that is safe and useful to show. Backend messages are
// designed to be client-safe (they never contain data values or internals), so they are shown
// for request-level errors; server faults get a generic message plus the request id.

import { ApiError, NETWORK_ERROR } from "../api/client";

export const RESULT_UNAVAILABLE_MESSAGE =
  "The result is currently unavailable. Please retry the job or contact support if the problem persists.";

export interface UserError {
  title: string;
  message: string;
  details: string[];
  reference: string | null;
}

interface ValidationDetail {
  loc?: unknown[];
  msg?: string;
}

function validationDetails(details: unknown): string[] {
  if (!Array.isArray(details)) return [];
  return details
    .slice(0, 10)
    .map((item: ValidationDetail) => {
      const field = Array.isArray(item.loc)
        ? item.loc.filter((part) => part !== "body").join(".")
        : "";
      return item.msg ? (field ? `${field}: ${item.msg}` : item.msg) : "";
    })
    .filter(Boolean);
}

// 429s carry fixed, client-safe messages (a daily limit says "tomorrow", a job cap says
// "wait for one to finish"); the title names the limit.
const TOO_MANY_TITLES: Record<string, string> = {
  TOO_MANY_LOGIN_ATTEMPTS: "Too many login attempts",
  TOO_MANY_ACTIVE_JOBS: "Too many jobs in progress",
  LLM_USAGE_LIMIT_EXCEEDED: "Daily limit reached",
};

function withRetryHint(message: string, error: ApiError): string {
  const details = error.details as { retry_after_seconds?: unknown } | null;
  const seconds = details?.retry_after_seconds;
  if (typeof seconds !== "number" || seconds <= 0) return message;
  const minutes = Math.ceil(seconds / 60);
  const wait = seconds < 60 ? `${seconds} seconds` : `${minutes} minute${minutes === 1 ? "" : "s"}`;
  return `${message} You can try again in about ${wait}.`;
}

export function toUserError(error: unknown): UserError {
  if (!(error instanceof ApiError)) {
    return {
      title: "Something went wrong",
      message: "An unexpected error occurred in the application. Please reload the page.",
      details: [],
      reference: null,
    };
  }
  const reference = error.requestId;
  if (error.code === NETWORK_ERROR) {
    return {
      title: "Connection problem",
      message: "The server could not be reached. Check your connection and try again.",
      details: [],
      reference: null,
    };
  }
  if (error.code === "JOB_RESULT_UNAVAILABLE") {
    return {
      title: "Result unavailable",
      message: RESULT_UNAVAILABLE_MESSAGE,
      details: [],
      reference,
    };
  }
  switch (error.status) {
    case 400:
      return { title: "Invalid request", message: error.message, details: [], reference };
    case 401:
      return {
        title: error.code === "INVALID_CREDENTIALS" ? "Login failed" : "Session ended",
        message:
          error.code === "INVALID_CREDENTIALS"
            ? "The email or password is incorrect."
            : "Your session has ended. Please log in again.",
        details: [],
        reference: null,
      };
    case 403:
      return { title: "Not allowed", message: error.message, details: [], reference };
    case 404:
      return {
        title: "Not found",
        message: "This item does not exist or you do not have access to it.",
        details: [],
        reference,
      };
    case 409:
      return { title: "Not possible right now", message: error.message, details: [], reference };
    case 413:
      return {
        title: "File too large",
        message: "The file exceeds the upload size limit.",
        details: [],
        reference,
      };
    case 415:
    case 422:
      return {
        title: "Please check your input",
        message: error.message,
        details: validationDetails(error.details),
        reference,
      };
    case 429:
      return {
        title: TOO_MANY_TITLES[error.code] ?? "Too many requests",
        message: withRetryHint(error.message || "Please wait a moment and try again.", error),
        details: [],
        reference,
      };
    case 502:
    case 503:
    case 504:
      if (error.code === "SERVER_BUSY") {
        // Every slot for this kind of work (training, upload, query) stayed busy.
        return {
          title: "Server busy",
          message: withRetryHint(error.message, error),
          details: [],
          reference,
        };
      }
      return {
        title: "Service temporarily unavailable",
        message:
          error.message ||
          "A service the application depends on is unavailable. Please try again later.",
        details: [],
        reference,
      };
    default:
      return {
        title: "Server error",
        message: "Something went wrong on our side. Please try again later.",
        details: [],
        reference,
      };
  }
}
