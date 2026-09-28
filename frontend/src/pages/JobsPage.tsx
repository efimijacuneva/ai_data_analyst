import { useEffect, useMemo, useState } from "react";

import { listDatasets, listJobs } from "../api/endpoints";
import type { JobStatus } from "../api/types";
import { EmptyState, ErrorMessage, Loading } from "../components/feedback";
import { JobsTable } from "../components/JobsTable";
import { useAsync } from "../hooks/useAsync";
import { isTerminal } from "../utils/format";

const PAGE_SIZE = 20;
const REFRESH_MS = 3000;
const STATUSES: JobStatus[] = ["queued", "running", "succeeded", "failed", "cancelled"];

export function JobsPage() {
  const [status, setStatus] = useState<JobStatus | "">("");
  const [offset, setOffset] = useState(0);
  const jobs = useAsync(
    () => listJobs({ status: status || undefined, limit: PAGE_SIZE, offset }),
    [status, offset],
  );
  const datasets = useAsync(() => listDatasets(), []);
  const names = useMemo(
    () => new Map((datasets.data?.items ?? []).map((dataset) => [dataset.id, dataset.name])),
    [datasets.data],
  );

  // Refresh while any listed job is still queued or running; stop once all are finished.
  const active = jobs.data?.items.some((job) => !isTerminal(job.status)) ?? false;
  const { reload } = jobs;
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(reload, REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [active, reload]);

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Jobs</h1>
          <p className="muted">
            Every question you asked, newest first. Open a job to see its result.
          </p>
        </div>
        <label className="inline">
          Status{" "}
          <select
            value={status}
            onChange={(event) => {
              setStatus(event.target.value as JobStatus | "");
              setOffset(0);
            }}
          >
            <option value="">All</option>
            {STATUSES.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
      </div>
      {jobs.loading && !jobs.data && <Loading />}
      {jobs.error !== null && <ErrorMessage error={jobs.error} onRetry={jobs.reload} />}
      {jobs.data && jobs.data.items.length === 0 && (
        <EmptyState title="No jobs">Open a dataset and ask a question to start one.</EmptyState>
      )}
      {jobs.data && jobs.data.items.length > 0 && (
        <>
          <JobsTable jobs={jobs.data.items} datasetNames={names} onChanged={jobs.reload} />
          <div className="pager">
            <button
              type="button"
              className="button secondary small"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              Previous
            </button>
            <span className="muted small">
              {offset + 1}–{offset + jobs.data.items.length} of {jobs.data.total}
            </span>
            <button
              type="button"
              className="button secondary small"
              disabled={offset + PAGE_SIZE >= jobs.data.total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              Next
            </button>
          </div>
        </>
      )}
    </div>
  );
}
