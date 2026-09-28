import { Navigate, NavLink, Outlet, useLocation } from "react-router";

import { useAuth } from "../auth/AuthContext";
import { Loading } from "./feedback";

/** Protected area: anonymous visitors are sent to the login page. */
export function RequireAuth() {
  const { status } = useAuth();
  const location = useLocation();
  if (status === "loading") return <Loading label="Restoring your session…" />;
  if (status === "anonymous")
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  return <AppLayout />;
}

function AppLayout() {
  const { user, logout } = useAuth();
  return (
    <div className="app">
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            ▦
          </span>
          AI Data Analyst
        </div>
        <nav aria-label="Main">
          <NavLink to="/datasets">Datasets</NavLink>
          <NavLink to="/jobs">Jobs</NavLink>
          <NavLink to="/models">Models</NavLink>
        </nav>
        <div className="user">
          <span className="muted small" title="Signed in">
            {user?.email}
          </span>
          <button type="button" className="button link" onClick={logout}>
            Log out
          </button>
        </div>
      </header>
      <main id="main" className="content">
        <Outlet />
      </main>
    </div>
  );
}
