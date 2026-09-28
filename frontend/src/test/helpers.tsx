import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";

import { App } from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { saveSession } from "../auth/tokenStore";
import { USER } from "./fixtures";

export interface Call {
  method: string;
  path: string;
  body: unknown;
  authorization: string | null;
}

type Reply = { status: number; body?: unknown };
type Handler = Reply | ((call: Call) => Reply | Promise<Reply>);

/** Replaces fetch with a table of "METHOD /path" → reply (path without /api/v1; a key with
 * a query string wins over one without). Unknown routes answer 404 in the backend's format. */
export function mockApi(routes: Record<string, Handler>) {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const method = init?.method ?? "GET";
    const headers = new Headers(init?.headers);
    const call: Call = {
      method,
      path: path + url.search,
      body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
      authorization: headers.get("Authorization"),
    };
    calls.push(call);
    const handler = routes[`${method} ${path}${url.search}`] ?? routes[`${method} ${path}`];
    const reply: Reply = !handler
      ? {
          status: 404,
          body: {
            error: { code: "NOT_FOUND", message: "Not found.", request_id: "r-404", details: null },
          },
        }
      : typeof handler === "function"
        ? await handler(call)
        : handler;
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock };
}

export function apiError(
  status: number,
  code: string,
  message: string,
  details: unknown = null,
): Reply {
  return { status, body: { error: { code, message, request_id: "req-123", details } } };
}

/** Renders the whole app at `path`; `authenticated` restores a session first. */
export function renderApp(path: string, { authenticated = true } = {}) {
  if (authenticated) saveSession("test-token", 1800);
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <App />
      </AuthProvider>
    </MemoryRouter>,
  );
}

export const ME = { "GET /auth/me": { status: 200, body: USER } };
