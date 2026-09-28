import { useState } from "react";
import { Link } from "react-router";

import { cancelJob } from "../api/endpoints";
import type { Job } from "../api/types";
import { formatDateTime, humanize, isCancellable } from "../utils/format";
import { ErrorMessage, StatusBadge } from "./feedback";

interface Props {
  jobs: Job[];
  datasetNames?: Map<string, string>;
  onChanged: () => void;
}

export function JobsTable({ jobs, datasetNames, onChanged }: Props) {
  const [cancelling, setCancelling] = useState<Set<string>>(new Set());
  const [error, setError] = useState<unknown>(null);

  const cancel = async (job: Job) => {
    setCancelling((current) => new Set(current).add(job.id));
    setError(null);
    try {
      await cancelJob(job.id);
      onChanged();
    } catch (reason) {
      setError(reason);
    } finally {
      setCancelling((current) => {
        const next = new Set(current);
        next.delete(job.id);
        return next;
      });
    }
  };

  return (
    <>
      {error !== null && <ErrorMessage error={error} />}
      <div className="table-wrap">
        <table className="list-table">
          <thead>
            <tr>
              <th scope="col">Submitted</th>
              <th scope="col">Type</th>
              {datasetNames && <th scope="col">Dataset</th>}
              <th scope="col">Status</th>
              <th scope="col">Finished</th>
              <th scope="col">
                <span className="visually-hidden">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {jobs.map((job) => (
              <tr key={job.id}>
                <td>
                  <Link to={`/jobs/${job.id}`}>{formatDateTime(job.created_at)}</Link>
                </td>
                <td>{job.job_type === "ml" ? "Predict (ML)" : "Analysis"}</td>
                {datasetNames && (
                  <td>
                    <Link to={`/datasets/${job.dataset_id}`}>
                      {datasetNames.get(job.dataset_id) ?? "Dataset"}
                    </Link>
                  </td>
                )}
                <td>
                  <StatusBadge status={job.status} />
                  {job.cancellation_requested && job.status === "running" && (
                    <span className="muted small"> cancelling…</span>
                  )}
                  {job.error_code && job.status === "failed" && (
                    <div className="muted small">{humanize(job.error_code.toLowerCase())}</div>
                  )}
                </td>
                <td>{formatDateTime(job.completed_at)}</td>
                <td className="actions">
                  <Link to={`/jobs/${job.id}`} className="button secondary small">
                    Open
                  </Link>
                  {isCancellable(job.status) && (
                    <button
                      type="button"
                      className="button secondary small"
                      disabled={cancelling.has(job.id) || job.cancellation_requested}
                      onClick={() => void cancel(job)}
                    >
                      {cancelling.has(job.id) ? "Cancelling…" : "Cancel"}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
