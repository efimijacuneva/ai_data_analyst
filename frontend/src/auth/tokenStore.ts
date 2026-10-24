// The access token lives in memory, mirrored to sessionStorage so a page reload in the same
// tab keeps the session (ADR-013). Never localStorage, never a URL, never a log line.

const STORAGE_KEY = "ada.session";

interface Session {
  token: string;
  expiresAt: number; // epoch milliseconds
}

let current: Session | null = null;
// Changes with every login and every end of a session. A request remembers the value it was
// sent with, so that its 401 can end only that session, never a newer one.
let generation = 0;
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
  generation += 1;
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
  if (had) generation += 1;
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

/** Identifies the current session (see endSession). */
export function sessionGeneration(): number {
  loadSession();
  return generation;
}

/** Ends the session only if it is still the one `sentWith` identified: a 401 for a request
 * sent before the user logged out and in again must not end the newer session. */
export function endSession(sentWith: number): void {
  if (sentWith === generation) clearSession();
}

/** Called when the session changes (login, logout, expiry, a 401 from the API). */
export function onSessionChange(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function notify(): void {
  listeners.forEach((listener) => listener());
}
