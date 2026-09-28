import { useRef, useState } from "react";
import type { FormEvent } from "react";

import { uploadDataset } from "../api/endpoints";
import type { DatasetUploadResponse } from "../api/types";
import { formatBytes } from "../utils/format";
import { ErrorMessage } from "./feedback";

interface Props {
  /** Set to add a new version to an existing dataset. */
  datasetId?: string;
  onUploaded: (response: DatasetUploadResponse) => void;
}

export function UploadPanel({ datasetId, onUploaded }: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<unknown>(null);
  const busy = useRef(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!file || busy.current) return;
    busy.current = true;
    setError(null);
    setProgress(0);
    try {
      const response = await uploadDataset(file, {
        datasetId,
        name: datasetId ? undefined : name.trim() || undefined,
        description: datasetId ? undefined : description.trim() || undefined,
        onProgress: setProgress,
      });
      setFile(null);
      setName("");
      setDescription("");
      onUploaded(response);
    } catch (reason) {
      setError(reason);
    } finally {
      busy.current = false;
      setProgress(null);
    }
  };

  const uploading = progress !== null;
  return (
    <form
      className="card form"
      onSubmit={submit}
      aria-label={datasetId ? "Upload a new version" : "Upload a dataset"}
    >
      <h2>{datasetId ? "Upload a new version" : "Upload a dataset"}</h2>
      <p className="muted small">
        CSV (UTF-8) or Excel (.xlsx). The file is validated, profiled and stored as a new version.
      </p>
      <label>
        File
        <input
          type="file"
          accept=".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          disabled={uploading}
          onChange={(event) => setFile(event.target.files?.[0] ?? null)}
        />
      </label>
      {file && (
        <p className="muted small">
          {file.name} · {formatBytes(file.size)}
        </p>
      )}
      {!datasetId && (
        <>
          <label>
            Name <span className="muted small">(optional; defaults to the file name)</span>
            <input
              type="text"
              maxLength={200}
              value={name}
              disabled={uploading}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label>
            Description <span className="muted small">(optional)</span>
            <textarea
              maxLength={2000}
              rows={2}
              value={description}
              disabled={uploading}
              onChange={(e) => setDescription(e.target.value)}
            />
          </label>
        </>
      )}
      {uploading && (
        <div>
          <progress max={1} value={progress} aria-label="Upload progress" />
          <span className="muted small">
            {progress < 1
              ? `Uploading… ${Math.round(progress * 100)}%`
              : "Validating and profiling…"}
          </span>
        </div>
      )}
      {error !== null && <ErrorMessage error={error} />}
      <button type="submit" className="button primary" disabled={!file || uploading}>
        {uploading ? "Uploading…" : "Upload"}
      </button>
    </form>
  );
}
