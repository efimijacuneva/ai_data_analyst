import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import { deleteDataset, getDataset, getDatasetVersion, listJobs } from "../api/endpoints";
import type { DatasetDetail, DatasetVersionDetail } from "../api/types";
import { AskForm } from "../components/AskForm";
import { EmptyState, ErrorMessage, Loading } from "../components/feedback";
import { JobsTable } from "../components/JobsTable";
import { ProfileView } from "../components/ProfileView";
import { UploadPanel } from "../components/UploadPanel";
import { useAsync } from "../hooks/useAsync";

export function DatasetDetailPage() {
  const { datasetId = "" } = useParams();
  const dataset = useAsync(() => getDataset(datasetId), [datasetId]);

  if (dataset.loading && !dataset.data) return <Loading />;
  if (dataset.error !== null)
    return <ErrorMessage error={dataset.error} onRetry={dataset.reload} />;
  if (!dataset.data) return null;
  return (
    <DatasetView key={dataset.data.updated_at} dataset={dataset.data} reload={dataset.reload} />
  );
}

function DatasetView({ dataset, reload }: { dataset: DatasetDetail; reload: () => void }) {
  const navigate = useNavigate();
  const latest = dataset.latest_version_detail;
  const [versionId, setVersionId] = useState<string>(latest?.id ?? "");
  const [showUpload, setShowUpload] = useState(false);
  const [deleteError, setDeleteError] = useState<unknown>(null);
  const version = useAsync<DatasetVersionDetail | null>(
    () =>
      !versionId
        ? Promise.resolve(null)
        : versionId === latest?.id
          ? Promise.resolve(latest)
          : getDatasetVersion(dataset.id, versionId),
    [dataset.id, versionId],
  );
  const jobs = useAsync(() => listJobs({ datasetId: dataset.id, limit: 10 }), [dataset.id]);

  const remove = async () => {
    if (
      !window.confirm(
        `Delete "${dataset.name}", all its versions and its jobs? This cannot be undone.`,
      )
    )
      return;
    try {
      await deleteDataset(dataset.id);
      navigate("/datasets", { replace: true });
    } catch (reason) {
      setDeleteError(reason);
    }
  };

  return (
    <div className="page">
      <nav className="breadcrumbs" aria-label="Breadcrumb">
        <Link to="/datasets">Datasets</Link> / <span>{dataset.name}</span>
      </nav>
      <div className="page-header">
        <div>
          <h1>{dataset.name}</h1>
          {dataset.description && <p className="muted">{dataset.description}</p>}
        </div>
        <div className="actions">
          <label className="inline">
            Version{" "}
            <select value={versionId} onChange={(event) => setVersionId(event.target.value)}>
              {dataset.versions.map((item) => (
                <option key={item.id} value={item.id}>
                  v{item.version_number} · {item.original_filename}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="button secondary"
            onClick={() => setShowUpload((value) => !value)}
          >
            New version
          </button>
          <button type="button" className="button danger" onClick={() => void remove()}>
            Delete
          </button>
        </div>
      </div>
      {deleteError !== null && <ErrorMessage error={deleteError} />}
      {showUpload && (
        <UploadPanel
          datasetId={dataset.id}
          onUploaded={() => {
            setShowUpload(false);
            reload();
          }}
        />
      )}
      <div className="grid-2">
        <div>
          {version.loading && <Loading />}
          {version.error !== null && (
            <ErrorMessage error={version.error} onRetry={version.reload} />
          )}
          {version.data && <ProfileView version={version.data} />}
        </div>
        <div className="stack">
          {versionId && <AskForm datasetId={dataset.id} versionId={versionId} />}
          <section aria-labelledby="dataset-jobs">
            <h2 id="dataset-jobs">Recent jobs on this dataset</h2>
            {jobs.error !== null && <ErrorMessage error={jobs.error} onRetry={jobs.reload} />}
            {jobs.data && jobs.data.items.length === 0 && (
              <EmptyState title="No jobs yet">Ask a question to start one.</EmptyState>
            )}
            {jobs.data && jobs.data.items.length > 0 && (
              <JobsTable jobs={jobs.data.items} onChanged={jobs.reload} />
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
