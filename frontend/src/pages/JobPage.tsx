import { useState } from "react";
import { Link, useParams } from "react-router";

import { cancelJob, getJobResult } from "../api/endpoints";
import type { Job } from "../api/types";
import { ErrorMessage, Loading, Notice, StatusBadge } from "../components/feedback";
import { FailureView, ResultView } from "../components/ResultView";
import { useAsync } from "../hooks/useAsync";
import { useJobPolling } from "../hooks/useJobPolling";
import { downloadTextFile } from "../utils/download";
import { formatDateTime, humanize, isCancellable, isTerminal } from "../utils/format";
import { buildMarkdownReport, isReportable, reportFilename } from "../utils/report";

export function JobPage() {
  const { jobId = "" } = useParams();
  const { job, error, update } = useJobPolling(jobId);

  if (error !== null) return <ErrorMessage error={error} />;
  if (!job) return <Loading label="Loading the job…" />;
  return (
    <div className="page">
      <nav className="breadcrumbs" aria-label="Breadcrumb">
        <Link to="/jobs">Jobs</Link> / <span>Job</span>
      </nav>
      <JobHeader job={job} onUpdated={update} />
      {isTerminal(job.status) ? <JobOutcome job={job} /> : <Progress job={job} />}
    </div>
  );
}

function JobHeader({ job, onUpdated }: { job: Job; onUpdated: (job: Job) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [requested, setRequested] = useState(false);

  const cancel = async () => {
    setBusy(true);
    setError(null);
    try {
      const { job: updated, accepted } = await cancelJob(job.id);
      setRequested(accepted);
      onUpdated(updated);
    } catch (reason) {
      setError(reason);
    } finally {
      setBusy(false);
    }
  };

  const pendingCancel = job.cancellation_requested && !isTerminal(job.status);
  return (
    <div className="page-header">
      <div>
        <h1>
          {job.job_type === "ml" ? "Prediction job" : "Analysis job"}{" "}
          <StatusBadge status={job.status} />
        </h1>
        <p className="muted small">
          <Link to={`/datasets/${job.dataset_id}`}>Dataset</Link> · submitted{" "}
          {formatDateTime(job.created_at)}
          {job.started_at && ` · started ${formatDateTime(job.started_at)}`}
          {job.completed_at && ` · finished ${formatDateTime(job.completed_at)}`}
          {job.retry_count > 0 && ` · retried ${job.retry_count}×`}
        </p>
        {(pendingCancel || (requested && !isTerminal(job.status))) && (
          <Notice>
            Cancellation requested. The job stops before its next step; work already in progress (a
            query, a model call or a training run) finishes first.
          </Notice>
        )}
        {error !== null && <ErrorMessage error={error} />}
      </div>
      {isCancellable(job.status) && (
        <button
          type="button"
          className="button secondary"
          disabled={busy || pendingCancel}
          onClick={() => void cancel()}
        >
          {busy ? "Cancelling…" : pendingCancel ? "Cancellation requested" : "Cancel job"}
        </button>
      )}
    </div>
  );
}

function Progress({ job }: { job: Job }) {
  return (
    <div className="card progress-card" aria-live="polite">
      <Loading
        label={job.status === "queued" ? "Waiting for a worker…" : "Working on your question…"}
      />
      <p className="muted small">
        {job.status === "queued"
          ? "The job is queued. It starts as soon as a worker is free."
          : "Planning, validating and computing the answer. This page updates automatically; you can leave it and come back from Jobs."}
      </p>
    </div>
  );
}

function JobOutcome({ job }: { job: Job }) {
  const outcome = useAsync(() => getJobResult(job.id), [job.id, job.status]);
  if (outcome.loading) return <Loading label="Loading the result…" />;
  if (outcome.error !== null)
    return <ErrorMessage error={outcome.error} onRetry={outcome.reload} />;
  const data = outcome.data;
  if (!data) return null;
  const result = data.outcome?.result;
  if (result) {
    return (
      <div className="stack">
        {isReportable(result) && (
          <div className="actions end">
            <button
              type="button"
              className="button secondary"
              onClick={() =>
                downloadTextFile(reportFilename(result, job), buildMarkdownReport(result, job))
              }
            >
              Download report (.md)
            </button>
          </div>
        )}
        <ResultView result={result} />
      </div>
    );
  }
  if (data.outcome?.failure) return <FailureView failure={data.outcome.failure} />;
  if (job.status === "cancelled") {
    return (
      <Notice>
        This job was cancelled{job.started_at ? "" : " before it started"}. No result was produced.
      </Notice>
    );
  }
  return (
    <div className="alert alert-error" role="alert">
      <strong>The job did not complete</strong>
      <p>{job.error_message ?? "No result was produced."}</p>
      {job.error_code && (
        <p className="muted small">Code: {humanize(job.error_code.toLowerCase())}</p>
      )}
    </div>
  );
}
