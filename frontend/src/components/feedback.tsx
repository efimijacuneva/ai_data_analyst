import type { ReactNode } from "react";

import type { JobStatus } from "../api/types";
import { toUserError } from "../utils/errors";
import { humanize } from "../utils/format";

export function ErrorMessage({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const { title, message, details, reference } = toUserError(error);
  return (
    <div className="alert alert-error" role="alert">
      <strong>{title}</strong>
      <p>{message}</p>
      {details.length > 0 && (
        <ul>
          {details.map((detail) => (
            <li key={detail}>{detail}</li>
          ))}
        </ul>
      )}
      {reference && <p className="muted small">Reference: {reference}</p>}
      {onRetry && (
        <button type="button" className="button secondary" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="loading" role="status" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      {label}
    </div>
  );
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <strong>{title}</strong>
      {children && <div className="muted">{children}</div>}
    </div>
  );
}

export function StatusBadge({ status }: { status: JobStatus | string }) {
  return <span className={`badge badge-${status}`}>{humanize(status)}</span>;
}

export function Notice({
  kind = "info",
  children,
}: {
  kind?: "info" | "warning";
  children: ReactNode;
}) {
  return (
    <div className={`alert alert-${kind}`} role="note">
      {children}
    </div>
  );
}
