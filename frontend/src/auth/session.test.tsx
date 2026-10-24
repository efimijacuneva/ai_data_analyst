import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { request } from "../api/client";
import { uploadDataset } from "../api/endpoints";
import { DATASET, page, USER } from "../test/fixtures";
import { apiError, ME, mockApi, renderApp } from "../test/helpers";
import { AuthProvider, useAuth } from "./AuthContext";
import { clearSession, getToken, onSessionChange, saveSession } from "./tokenStore";

type Reply = { status: number; body?: unknown };

/** An answer the test sends when it chooses: the request stays open until then. */
function deferred() {
  let send: (reply: Reply) => void = () => undefined;
  const reply = new Promise<Reply>((resolve) => {
    send = resolve;
  });
  return { reply, send };
}

const UNAUTHORIZED = apiError(401, "UNAUTHORIZED", "Not authenticated.");

/** Lets an answer that was just sent run through fetch, the client and the page. */
async function settle() {
  for (let turn = 0; turn < 3; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

/** XMLHttpRequest for uploads: sends nothing; the test answers it. */
class FakeXhr {
  static sent: FakeXhr[] = [];
  status = 0;
  responseText = "";
  headers: Record<string, string> = {};
  upload: { onprogress: ((event: ProgressEvent) => void) | null } = { onprogress: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  open() {}
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value;
  }
  send() {
    FakeXhr.sent.push(this);
  }
  abort() {}
  answer(reply: Reply) {
    this.status = reply.status;
    this.responseText = JSON.stringify(reply.body);
    this.onload?.();
  }
}

describe("a 401 ends only the session its request was sent with", () => {
  it("leaves a session started after the request alone", async () => {
    saveSession("old-token", 1800);
    const slow = deferred();
    const { calls } = mockApi({ "GET /datasets": () => slow.reply });
    const pending = request("/datasets").catch((error: unknown) => error);
    await waitFor(() => expect(calls).toHaveLength(1));

    clearSession(); // logged out...
    saveSession("new-token", 1800); // ...and in again, before the old request answered
    slow.send(UNAUTHORIZED);

    expect(await pending).toMatchObject({ status: 401, code: "UNAUTHORIZED" });
    expect(calls[0]?.authorization).toBe("Bearer old-token");
    expect(getToken()).toBe("new-token");
  });

  it("still ends the session it was sent with", async () => {
    saveSession("token", 1800);
    const slow = deferred();
    mockApi({ "GET /datasets": () => slow.reply });
    const pending = request("/datasets").catch(() => undefined);

    slow.send(UNAUTHORIZED);
    await pending;

    expect(getToken()).toBeNull();
  });

  it("cannot end a session when it was sent without one", async () => {
    const slow = deferred();
    mockApi({ "GET /datasets": () => slow.reply });
    const pending = request("/datasets").catch(() => undefined);

    saveSession("new-token", 1800);
    slow.send(UNAUTHORIZED);
    await pending;

    expect(getToken()).toBe("new-token");
  });

  it("ends a session once however many of its requests answer 401", async () => {
    saveSession("token", 1800);
    mockApi({ "GET /datasets": UNAUTHORIZED, "GET /jobs": UNAUTHORIZED });
    const changes = vi.fn();
    const stop = onSessionChange(changes);

    await Promise.all([request("/datasets"), request("/jobs")].map((p) => p.catch(() => null)));
    stop();

    expect(changes).toHaveBeenCalledTimes(1);
    expect(getToken()).toBeNull();
  });

  it("does not bring back a session that was logged out while a request was open", async () => {
    saveSession("token", 1800);
    const slow = deferred();
    mockApi({ "GET /datasets": () => slow.reply });
    const pending = request("/datasets");

    clearSession();
    slow.send({ status: 200, body: page([DATASET]) });
    await pending;

    expect(getToken()).toBeNull();
  });

  it("applies to uploads too", async () => {
    const original = globalThis.XMLHttpRequest;
    vi.stubGlobal("XMLHttpRequest", FakeXhr);
    FakeXhr.sent = [];
    try {
      saveSession("old-token", 1800);
      const old = uploadDataset(new File(["a\n1\n"], "a.csv")).catch((error: unknown) => error);
      clearSession();
      saveSession("new-token", 1800);
      FakeXhr.sent[0]?.answer(UNAUTHORIZED);

      expect(await old).toMatchObject({ status: 401 });
      expect(FakeXhr.sent[0]?.headers.Authorization).toBe("Bearer old-token");
      expect(getToken()).toBe("new-token");

      const current = uploadDataset(new File(["a\n1\n"], "a.csv")).catch(() => undefined);
      FakeXhr.sent[1]?.answer(UNAUTHORIZED);
      await current;

      expect(getToken()).toBeNull();
    } finally {
      vi.stubGlobal("XMLHttpRequest", original);
    }
  });
});

describe("logging out and in while an old request is open", () => {
  it("keeps the new session when the old request answers 401", async () => {
    const slow = deferred();
    let datasetLoads = 0;
    const { calls } = mockApi({
      ...ME,
      "POST /auth/login": {
        status: 200,
        body: { access_token: "jwt-new", token_type: "bearer", expires_in: 1800 },
      },
      "GET /datasets": () => {
        datasetLoads += 1;
        return datasetLoads === 1 ? slow.reply : { status: 200, body: page([DATASET]) };
      },
    });
    renderApp("/datasets"); // the restored session loads the list; that request stays open
    const user = userEvent.setup();
    await waitFor(() => expect(datasetLoads).toBe(1));

    await user.click(await screen.findByRole("button", { name: "Log out" }));
    await user.type(await screen.findByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText(/^Password/), "correct-horse-battery");
    await user.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByRole("link", { name: "sales" })).toBeInTheDocument();

    slow.send(UNAUTHORIZED); // the old session's request answers at last
    await settle();

    const lists = calls.filter(
      (call) => call.method === "GET" && call.path.startsWith("/datasets?"),
    );
    expect(getToken()).toBe("jwt-new");
    expect(screen.getByRole("link", { name: "sales" })).toBeInTheDocument();
    expect(screen.queryByText("Your session has ended. Please log in again.")).toBeNull();
    expect(lists.map((call) => call.authorization)).toEqual([
      "Bearer test-token",
      "Bearer jwt-new",
    ]);
  });
});

describe("login attempts cannot overtake each other or a logout", () => {
  const token = (name: string): Reply => ({
    status: 200,
    body: { access_token: name, token_type: "bearer", expires_in: 1800 },
  });

  /** The auth context on its own; `auth()` is its latest value. */
  function renderAuth() {
    let latest: ReturnType<typeof useAuth> | null = null;
    function Probe() {
      latest = useAuth();
      return <p>{`${latest.status}:${latest.user?.email ?? "nobody"}`}</p>;
    }
    render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );
    return () => {
      if (latest === null) throw new Error("not rendered");
      return latest;
    };
  }

  /** Starts a login; its outcome (true, false or the error) once it settles. */
  function startLogin(auth: () => ReturnType<typeof useAuth>, email: string) {
    let outcome: Promise<unknown> = Promise.resolve();
    act(() => {
      outcome = auth()
        .login(email, "correct-horse-battery")
        .catch((error: unknown) => error);
    });
    return outcome;
  }

  async function answer(reply: { send: (reply: Reply) => void }, response: Reply) {
    await act(async () => {
      reply.send(response);
      await settle();
    });
  }

  it("keeps the latest attempt when an earlier one answers last", async () => {
    const first = deferred();
    const second = deferred();
    const answers = [first, second];
    const { calls } = mockApi({
      "POST /auth/login": () => answers.shift()?.reply ?? token("unexpected"),
      "GET /auth/me": (call) => ({
        status: 200,
        body: { ...USER, email: call.authorization === "Bearer jwt-second" ? "second@x.io" : "?" },
      }),
    });
    const auth = renderAuth();

    const earlier = startLogin(auth, "first@x.io");
    const later = startLogin(auth, "second@x.io");
    await answer(second, token("jwt-second"));
    await answer(first, token("jwt-first")); // the earlier attempt answers last

    expect(await later).toBe(true);
    expect(await earlier).toBe(false);
    expect(getToken()).toBe("jwt-second");
    expect(screen.getByText("authenticated:second@x.io")).toBeInTheDocument();
    expect(calls.filter((call) => call.path === "/auth/me")).toHaveLength(1);
  });

  it("drops an earlier attempt that answers first", async () => {
    const first = deferred();
    const second = deferred();
    const answers = [first, second];
    mockApi({ "POST /auth/login": () => answers.shift()?.reply ?? token("unexpected"), ...ME });
    const auth = renderAuth();

    const earlier = startLogin(auth, "first@x.io");
    const later = startLogin(auth, "second@x.io");
    await answer(first, token("jwt-first"));

    expect(await earlier).toBe(false);
    expect(getToken()).toBeNull(); // never saved: a later attempt had started
    await answer(second, token("jwt-second"));
    expect(await later).toBe(true);
    expect(getToken()).toBe("jwt-second");
  });

  it("stays logged out when the user logs out before the login answers", async () => {
    const reply = deferred();
    mockApi({ "POST /auth/login": () => reply.reply, ...ME });
    const auth = renderAuth();

    const pending = startLogin(auth, "a@x.io");
    act(() => auth().logout());
    await answer(reply, token("jwt-late"));

    expect(await pending).toBe(false);
    expect(getToken()).toBeNull();
    expect(screen.getByText("anonymous:nobody")).toBeInTheDocument();
  });

  it("stays logged out when the user logs out while the account is loading", async () => {
    const me = deferred();
    mockApi({ "POST /auth/login": token("jwt-1"), "GET /auth/me": () => me.reply });
    const auth = renderAuth();

    const pending = startLogin(auth, "a@x.io");
    await waitFor(() => expect(getToken()).toBe("jwt-1"));
    act(() => auth().logout());
    await answer(me, { status: 200, body: USER });

    expect(await pending).toBe(false);
    expect(getToken()).toBeNull();
    expect(screen.getByText("anonymous:nobody")).toBeInTheDocument();
    expect(auth().sessionEnded).toBe(false); // the user's own logout, not an expiry
  });

  it("keeps no session when the account cannot be loaded", async () => {
    mockApi({
      "POST /auth/login": token("jwt-1"),
      "GET /auth/me": apiError(503, "SERVICE_UNAVAILABLE", "Try again later."),
    });
    const auth = renderAuth();

    const outcome = await startLogin(auth, "a@x.io");
    await act(settle);

    expect(outcome).toMatchObject({ status: 503, code: "SERVICE_UNAVAILABLE" });
    expect(getToken()).toBeNull();
    expect(window.sessionStorage.length).toBe(0); // nothing to restore after a reload
    expect(screen.getByText("anonymous:nobody")).toBeInTheDocument();
  });

  it("the login page follows its latest submission", async () => {
    const first = deferred();
    const second = deferred();
    const answers = [first, second];
    mockApi({
      "POST /auth/login": () => answers.shift()?.reply ?? token("unexpected"),
      ...ME,
      "GET /datasets": { status: 200, body: page([DATASET]) },
    });
    renderApp("/login", { authenticated: false });
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText(/^Password/), "correct-horse-battery");
    await user.click(screen.getByRole("button", { name: "Log in" }));
    const form = screen.getByRole("button", { name: "Logging in…" }).closest("form");
    if (form === null) throw new Error("no form");
    fireEvent.submit(form); // submitted again (Enter) while the first one is on its way

    await answer(first, apiError(401, "INVALID_CREDENTIALS", "Invalid email or password."));
    expect(screen.queryByText("Invalid email or password.")).toBeNull(); // overtaken: not shown
    expect(screen.getByRole("button", { name: "Logging in…" })).toBeDisabled();
    await answer(second, token("jwt-second"));

    expect(await screen.findByRole("link", { name: "sales" })).toBeInTheDocument();
    expect(getToken()).toBe("jwt-second");
  });
});
