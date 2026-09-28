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
import { clearSession, loadSession, onSessionChange, saveSession } from "./tokenStore";

type AuthStatus = "loading" | "authenticated" | "anonymous";

interface AuthState {
  status: AuthStatus;
  user: User | null;
  /** True when the last session ended without the user logging out (expiry, 401). */
  sessionEnded: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>(() => (loadSession() ? "loading" : "anonymous"));
  const [user, setUser] = useState<User | null>(null);
  const [sessionEnded, setSessionEnded] = useState(false);
  const loggingOut = useRef(false);

  // A session restored from sessionStorage: confirm it with the backend.
  useEffect(() => {
    if (status !== "loading") return;
    let active = true;
    api
      .me()
      .then((current) => {
        if (!active) return;
        setUser(current);
        setStatus("authenticated");
      })
      .catch(() => {
        if (!active) return;
        clearSession();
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
    const timer = window.setTimeout(clearSession, Math.max(0, session.expiresAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [status]);

  const login = useCallback(async (email: string, password: string) => {
    const token = await api.login(email, password);
    saveSession(token.access_token, token.expires_in);
    const current = await api.me();
    setUser(current);
    setSessionEnded(false);
    setStatus("authenticated");
  }, []);

  const logout = useCallback(() => {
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
