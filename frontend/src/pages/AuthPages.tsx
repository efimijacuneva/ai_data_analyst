import { useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router";

import { register } from "../api/endpoints";
import { useAuth } from "../auth/AuthContext";
import { ErrorMessage, Notice } from "../components/feedback";

const PASSWORD_MIN = 12;
const PASSWORD_MAX = 128;

function AuthCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="auth">
      <div className="card auth-card">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            ▦
          </span>
          AI Data Analyst
        </div>
        <h1>{title}</h1>
        {children}
      </div>
    </main>
  );
}

export function LoginPage() {
  const { status, login, sessionEnded } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const state = location.state as { from?: string; registered?: boolean } | null;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const submits = useRef(0); // the latest submission decides what the form shows

  if (status === "authenticated") return <Navigate to={state?.from ?? "/datasets"} replace />;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    submits.current += 1;
    const submission = submits.current;
    setBusy(true);
    setError(null);
    try {
      if (await login(email.trim(), password)) {
        navigate(state?.from ?? "/datasets", { replace: true });
      } else if (submission === submits.current) {
        setBusy(false); // overtaken by a logout: nothing happened
      }
    } catch (reason) {
      if (submission !== submits.current) return; // a later submission is on its way
      setError(reason);
      setBusy(false);
    }
  };

  return (
    <AuthCard title="Log in">
      {state?.registered && <Notice>Your account was created. Please log in.</Notice>}
      {sessionEnded && !state?.registered && (
        <Notice>Your session has ended. Please log in again.</Notice>
      )}
      {error !== null && <ErrorMessage error={error} />}
      <form onSubmit={submit} className="form">
        <label>
          Email
          <input
            type="email"
            autoComplete="username"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </label>
        <label>
          Password
          <input
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "Logging in…" : "Log in"}
        </button>
      </form>
      <p className="muted">
        No account yet? <Link to="/register">Create one</Link>
      </p>
    </AuthCard>
  );
}

export function RegisterPage() {
  const { status } = useAuth();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (status === "authenticated") return <Navigate to="/datasets" replace />;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError(null);
    if (password.length < PASSWORD_MIN) {
      setProblem(`The password needs at least ${PASSWORD_MIN} characters.`);
      return;
    }
    if (password !== confirm) {
      setProblem("The passwords do not match.");
      return;
    }
    setProblem(null);
    setBusy(true);
    try {
      await register(email.trim(), password);
      navigate("/login", { replace: true, state: { registered: true } });
    } catch (reason) {
      setError(reason);
      setBusy(false);
    }
  };

  return (
    <AuthCard title="Create an account">
      {problem && (
        <div className="alert alert-error" role="alert">
          {problem}
        </div>
      )}
      {error !== null && <ErrorMessage error={error} />}
      <form onSubmit={submit} className="form">
        <label>
          Email
          <input
            type="email"
            autoComplete="username"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </label>
        <label>
          Password
          <input
            type="password"
            autoComplete="new-password"
            required
            maxLength={PASSWORD_MAX}
            aria-describedby="password-help"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
          <span id="password-help" className="muted small">
            {PASSWORD_MIN}–{PASSWORD_MAX} characters. A passphrase works well.
          </span>
        </label>
        <label>
          Repeat password
          <input
            type="password"
            autoComplete="new-password"
            required
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        </label>
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "Creating account…" : "Create account"}
        </button>
      </form>
      <p className="muted">
        Already registered? <Link to="/login">Log in</Link>
      </p>
    </AuthCard>
  );
}
