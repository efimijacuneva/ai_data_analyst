import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";

import * as api from "../api/endpoints";
import type { User } from "../api/types";
import {
  clearSession,
  endSession,
  loadSession,
  onSessionChange,
  saveSession,
  sessionGeneration,
} from "./tokenStore";

type AuthStatus = "loading" | "authenticated" | "anonymous";

interface AuthState {
  status: AuthStatus;
  user: User | null;
  /** True when the last session ended without the user logging out (expiry, 401). */
  sessionEnded: boolean;
  /** Resolves true once this attempt is the session; false when a later attempt or a
   * logout overtook it (nothing was changed); rejects with the error of a failed attempt. */
  login: (email: string, password: string) => Promise<boolean>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>(() => (loadSession() ? "loading" : "anonymous"));
  const [user, setUser] = useState<User | null>(null);
  const [sessionEnded, setSessionEnded] = useState(false);
  const loggingOut = useRef(false);
  // Counts login attempts and logouts. An attempt checks it after every await: once another
  // attempt has started or the user has logged out, its late answers change nothing.
  const attempts = useRef(0);

  // A session restored from sessionStorage: confirm it with the backend.
  useEffect(() => {
    if (status !== "loading") return;
    let active = true;
    const restored = sessionGeneration();
    // A late answer about the restored session must not touch a session started meanwhile.
    const stale = () => !active || sessionGeneration() !== restored;
    api
      .me()
      .then((current) => {
        if (stale()) return;
        setUser(current);
        setStatus("authenticated");
      })
      .catch(() => {
        if (stale()) return;
        endSession(restored);
        setUser(null);
        setStatus("anonymous");
      });
    return () => {
      active = false;
    };
  }, [status]);

  // Any end of the session (logout, expiry, a 401 anywhere) brings the UI back to login.
  useEffect(
    () =>
      onSessionChange(() => {
        if (loadSession() === null) {
          setSessionEnded(!loggingOut.current);
          loggingOut.current = false;
          setUser(null);
          setStatus("anonymous");
        }
      }),
    [],
  );

  // Log out when the token expires (the backend issues no refresh tokens).
  useEffect(() => {
    if (status !== "authenticated") return;
    const session = loadSession();
    if (!session) return;
    const timed = sessionGeneration();
    const timer = window.setTimeout(
      () => endSession(timed),
      Math.max(0, session.expiresAt - Date.now()),
    );
    return () => window.clearTimeout(timer);
  }, [status]);

  const login = useCallback(async (email: string, password: string) => {
    attempts.current += 1;
    const attempt = attempts.current;
    const overtaken = () => attempts.current !== attempt;
    // The error of an attempt that was overtaken is not this attempt's to report.
    const unlessOvertaken = (error: unknown) => {
      if (overtaken()) return null;
      throw error;
    };
    const token = await api.login(email, password).catch(unlessOvertaken);
    if (token === null || overtaken()) return false;
    saveSession(token.access_token, token.expires_in);
    const saved = sessionGeneration();
    const current = await api.me().catch((error: unknown) => {
      endSession(saved); // a session whose user could not be loaded is not kept
      return unlessOvertaken(error);
    });
    // Overtaken, or the session ended meanwhile (a logout, a 401): it stays ended.
    if (current === null || overtaken() || sessionGeneration() !== saved) return false;
    setUser(current);
    setSessionEnded(false);
    setStatus("authenticated");
    return true;
  }, []);

  const logout = useCallback(() => {
    attempts.current += 1; // a login still on its way is abandoned
    if (loadSession() === null) return;
    loggingOut.current = true;
    clearSession();
  }, []);

  const value = useMemo(
    () => ({ status, user, sessionEnded, login, logout }),
    [status, user, sessionEnded, login, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const context = useContext(AuthContext);
  if (!context) throw new Error("useAuth must be used inside AuthProvider");
  return context;
}
