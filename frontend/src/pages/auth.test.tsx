import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { getToken, saveSession } from "../auth/tokenStore";
import { DATASET, USER, page } from "../test/fixtures";
import { apiError, ME, mockApi, renderApp } from "../test/helpers";

describe("authentication", () => {
  it("sends anonymous visitors to the login page", async () => {
    mockApi({});

    renderApp("/datasets", { authenticated: false });

    expect(await screen.findByRole("heading", { name: "Log in" })).toBeInTheDocument();
  });

  it("logs in, keeps the token out of the URL and opens the requested page", async () => {
    const { calls } = mockApi({
      "POST /auth/login": {
        status: 200,
        body: { access_token: "jwt-abc", token_type: "bearer", expires_in: 1800 },
      },
      ...ME,
      "GET /datasets": { status: 200, body: page([DATASET]) },
    });
    renderApp("/datasets", { authenticated: false });
    const user = userEvent.setup();

    await user.type(await screen.findByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText(/^Password/), "correct-horse-battery");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("heading", { name: "Datasets" })).toBeInTheDocument();
    expect(screen.getByText(USER.email)).toBeInTheDocument();
    expect(getToken()).toBe("jwt-abc");
    expect(window.location.href).not.toContain("jwt-abc");
    // The heading renders before the page asks for its list: wait for that request.
    await waitFor(() =>
      expect(calls.find((call) => call.path.startsWith("/datasets"))?.authorization).toBe(
        "Bearer jwt-abc",
      ),
    );
  });

  it("shows a clear message for wrong credentials", async () => {
    mockApi({
      "POST /auth/login": apiError(401, "INVALID_CREDENTIALS", "Invalid email or password."),
    });
    renderApp("/login", { authenticated: false });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText("Email"), "analyst@example.com");
    await user.type(screen.getByLabelText(/^Password/), "wrong-password-123");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The email or password is incorrect.",
    );
    expect(getToken()).toBeNull();
  });

  it("validates the password before registering, then registers", async () => {
    const { calls } = mockApi({ "POST /auth/register": { status: 201, body: USER } });
    renderApp("/register", { authenticated: false });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText("Email"), "new@example.com");
    await user.type(screen.getByLabelText(/^Password/), "short");
    await user.type(screen.getByLabelText("Repeat password"), "short");
    await user.click(screen.getByRole("button", { name: "Create account" }));
    expect(screen.getByRole("alert")).toHaveTextContent("at least 12 characters");
    expect(calls).toHaveLength(0);

    await user.clear(screen.getByLabelText(/^Password/));
    await user.clear(screen.getByLabelText("Repeat password"));
    await user.type(screen.getByLabelText(/^Password/), "a-long-enough-passphrase");
    await user.type(screen.getByLabelText("Repeat password"), "a-long-enough-passphrase");
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("Your account was created. Please log in.")).toBeInTheDocument();
    expect(calls[0]?.body).toEqual({
      email: "new@example.com",
      password: "a-long-enough-passphrase",
    });
  });

  it("shows the backend's reason when registration is refused", async () => {
    mockApi({
      "POST /auth/register": apiError(
        409,
        "EMAIL_ALREADY_REGISTERED",
        "This email is already registered.",
      ),
    });
    renderApp("/register", { authenticated: false });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText("Email"), "taken@example.com");
    await user.type(screen.getByLabelText(/^Password/), "a-long-enough-passphrase");
    await user.type(screen.getByLabelText("Repeat password"), "a-long-enough-passphrase");
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("This email is already registered.");
  });

  it("returns to the login page when the session expires mid-use", async () => {
    mockApi({ ...ME, "GET /datasets": apiError(401, "UNAUTHORIZED", "Not authenticated.") });

    renderApp("/datasets");

    expect(
      await screen.findByText("Your session has ended. Please log in again."),
    ).toBeInTheDocument();
    expect(getToken()).toBeNull();
  });

  it("logs out", async () => {
    mockApi({ ...ME, "GET /datasets": { status: 200, body: page([]) } });
    renderApp("/datasets");
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Log out" }));

    expect(await screen.findByRole("heading", { name: "Log in" })).toBeInTheDocument();
    expect(screen.queryByText("Your session has ended. Please log in again.")).toBeNull();
    expect(window.sessionStorage.getItem("ada.session")).toBeNull();
  });

  it("drops a stored session the backend no longer accepts", async () => {
    saveSession("revoked", 1800);
    mockApi({ "GET /auth/me": apiError(401, "UNAUTHORIZED", "Not authenticated.") });

    renderApp("/jobs", { authenticated: false });

    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Log in" })).toBeInTheDocument(),
    );
    expect(getToken()).toBeNull();
  });
});
