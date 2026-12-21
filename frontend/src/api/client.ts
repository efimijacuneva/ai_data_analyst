// The only place that talks HTTP. Every backend error arrives as
// {"error": {code, message, request_id, details}} and becomes an ApiError; nothing else
// (stack traces, raw bodies) is ever surfaced.

import { endSession, getToken, sessionGeneration } from "../auth/tokenStore";
import type { ErrorBody } from "./types";

export const API_BASE = "/api/v1";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly details: unknown;

  constructor(status: number, body: Partial<ErrorBody>) {
    super(body.message ?? "Request failed.");
    this.name = "ApiError";
    this.status = status;
    this.code = body.code ?? "HTTP_ERROR";
    this.requestId = body.request_id ?? null;
    this.details = body.details ?? null;
  }
}

export const NETWORK_ERROR = "NETWORK_ERROR";

function errorBody(parsed: unknown): Partial<ErrorBody> {
  if (parsed && typeof parsed === "object" && "error" in parsed) {
    const error = (parsed as { error: unknown }).error;
    if (error && typeof error === "object") return error as Partial<ErrorBody>;
  }
  return {};
}

/** `sentWith`: the session the request was sent with (sessionGeneration), null without one. */
export function toApiError(status: number, parsed: unknown, sentWith: number | null): ApiError {
  const body = errorBody(parsed);
  if (status === 401 && sentWith !== null && !body.code?.startsWith("INVALID_CREDENTIALS")) {
    // Expired, revoked or forged token: the session it was sent with is over (a newer one,
    // after logging in again meanwhile, stays).
    endSession(sentWith);
  }
  return new ApiError(status, body);
}

interface RequestOptions {
  method?: "GET" | "POST" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  auth?: boolean;
}

export interface ApiResponse<T> {
  status: number;
  data: T;
}

export async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<ApiResponse<T>> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const token = options.auth === false ? null : getToken();
  const sentWith = token ? sessionGeneration() : null;
  if (token) headers.Authorization = `Bearer ${token}`;

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      credentials: "same-origin",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, { code: NETWORK_ERROR, message: "The server could not be reached." });
  }

  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null; // e.g. an HTML error page from a proxy: never shown to the user
    }
  }
  if (!response.ok) throw toApiError(response.status, parsed, sentWith);
  return { status: response.status, data: parsed as T };
}
