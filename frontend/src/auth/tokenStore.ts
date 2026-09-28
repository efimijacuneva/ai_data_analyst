// The access token lives in memory, mirrored to sessionStorage so a page reload in the same
// tab keeps the session (ADR-013). Never localStorage, never a URL, never a log line.

const STORAGE_KEY = "ada.session";

interface Session {
  token: string;
  expiresAt: number; // epoch milliseconds
}

let current: Session | null = null;
const listeners = new Set<() => void>();

function readStorage(): Session | null {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<Session>;
    if (typeof parsed.token !== "string" || typeof parsed.expiresAt !== "number") return null;
    return { token: parsed.token, expiresAt: parsed.expiresAt };
  } catch {
    return null; // storage blocked or corrupt: behave as logged out
  }
}

export function loadSession(): Session | null {
  current = current ?? readStorage();
  if (current && current.expiresAt <= Date.now()) {
    clearSession();
  }
  return current;
}

export function saveSession(token: string, expiresInSeconds: number): Session {
  current = { token, expiresAt: Date.now() + expiresInSeconds * 1000 };
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(current));
  } catch {
    // memory only (e.g. storage disabled): the session ends with the tab
  }
  notify();
  return current;
}

export function clearSession(): void {
  const had = current !== null;
  current = null;
  try {
    window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // nothing stored
  }
  if (had) notify();
}

export function getToken(): string | null {
  const session = loadSession();
  return session ? session.token : null;
}

/** Called when the session changes (login, logout, expiry, a 401 from the API). */
export function onSessionChange(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function notify(): void {
  listeners.forEach((listener) => listener());
}
