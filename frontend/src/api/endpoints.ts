// Typed wrappers for the backend endpoints the UI uses (see docs/api.md). No endpoint or
// field here is invented: each mirrors an implemented route.

import { getToken, sessionGeneration } from "../auth/tokenStore";
import { API_BASE, ApiError, NETWORK_ERROR, request, toApiError } from "./client";
import type {
  Dataset,
  DatasetDetail,
  DatasetUploadResponse,
  DatasetVersionDetail,
  Job,
  JobResult,
  JobStatus,
  JobType,
  JsonScalar,
  ModelInfo,
  Page,
  PredictionResult,
  TokenResponse,
  User,
} from "./types";

// --- auth ---------------------------------------------------------------------------------------

export async function register(email: string, password: string): Promise<User> {
  return (
    await request<User>("/auth/register", {
      method: "POST",
      body: { email, password },
      auth: false,
    })
  ).data;
}

export async function login(email: string, password: string): Promise<TokenResponse> {
  return (
    await request<TokenResponse>("/auth/login", {
      method: "POST",
      body: { email, password },
      auth: false,
    })
  ).data;
}

export async function me(): Promise<User> {
  return (await request<User>("/auth/me")).data;
}

// --- datasets -----------------------------------------------------------------------------------

export async function listDatasets(limit = 100, offset = 0): Promise<Page<Dataset>> {
  return (await request<Page<Dataset>>(`/datasets?limit=${limit}&offset=${offset}`)).data;
}

export async function getDataset(datasetId: string): Promise<DatasetDetail> {
  return (await request<DatasetDetail>(`/datasets/${encodeURIComponent(datasetId)}`)).data;
}

export async function getDatasetVersion(
  datasetId: string,
  versionId: string,
): Promise<DatasetVersionDetail> {
  return (
    await request<DatasetVersionDetail>(
      `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}`,
    )
  ).data;
}

export async function deleteDataset(datasetId: string): Promise<void> {
  await request<null>(`/datasets/${encodeURIComponent(datasetId)}`, { method: "DELETE" });
}

export interface UploadOptions {
  name?: string;
  description?: string;
  datasetId?: string; // add a new version to this dataset
  onProgress?: (fraction: number) => void;
  signal?: AbortSignal;
}

function parseJson(text: string): unknown {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null; // e.g. an HTML error page from a proxy: never shown to the user
  }
}

/** Multipart upload through XMLHttpRequest, which (unlike fetch) reports upload progress. */
export function uploadDataset(
  file: File,
  options: UploadOptions = {},
): Promise<DatasetUploadResponse> {
  const form = new FormData();
  form.append("file", file);
  if (options.name) form.append("name", options.name);
  if (options.description) form.append("description", options.description);
  if (options.datasetId) form.append("dataset_id", options.datasetId);

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API_BASE}/datasets/upload`);
    xhr.setRequestHeader("Accept", "application/json");
    const token = getToken();
    const sentWith = token ? sessionGeneration() : null;
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) options.onProgress?.(event.loaded / event.total);
    };
    xhr.onload = () => {
      const parsed = parseJson(xhr.responseText);
      if (xhr.status >= 200 && xhr.status < 300) resolve(parsed as DatasetUploadResponse);
      else reject(toApiError(xhr.status, parsed, sentWith));
    };
    xhr.onerror = () =>
      reject(new ApiError(0, { code: NETWORK_ERROR, message: "The server could not be reached." }));
    xhr.onabort = () => reject(new DOMException("Upload cancelled", "AbortError"));
    options.signal?.addEventListener("abort", () => xhr.abort());
    xhr.send(form);
  });
}

// --- jobs ---------------------------------------------------------------------------------------

export async function submitJob(
  datasetId: string,
  jobType: JobType,
  question: string,
  versionId?: string,
): Promise<Job> {
  const body: Record<string, string> = { job_type: jobType, question };
  if (versionId) body.version_id = versionId;
  return (
    await request<Job>(`/datasets/${encodeURIComponent(datasetId)}/jobs`, { method: "POST", body })
  ).data;
}

export interface JobFilters {
  status?: JobStatus;
  datasetId?: string;
  limit?: number;
  offset?: number;
}

export async function listJobs(filters: JobFilters = {}): Promise<Page<Job>> {
  const params = new URLSearchParams({
    limit: String(filters.limit ?? 20),
    offset: String(filters.offset ?? 0),
  });
  if (filters.status) params.set("status", filters.status);
  if (filters.datasetId) params.set("dataset_id", filters.datasetId);
  return (await request<Page<Job>>(`/jobs?${params.toString()}`)).data;
}

export async function getJob(jobId: string, signal?: AbortSignal): Promise<Job> {
  return (await request<Job>(`/jobs/${encodeURIComponent(jobId)}`, { signal })).data;
}

/** 200: cancelled at once (it was queued); 202: cancellation requested (it is running). */
export async function cancelJob(jobId: string): Promise<{ job: Job; accepted: boolean }> {
  const response = await request<Job>(`/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  });
  return { job: response.data, accepted: response.status === 202 };
}

export async function getJobResult(jobId: string, signal?: AbortSignal): Promise<JobResult> {
  return (await request<JobResult>(`/jobs/${encodeURIComponent(jobId)}/result`, { signal })).data;
}

// --- models -------------------------------------------------------------------------------------

export async function listModels(limit = 50, offset = 0): Promise<Page<ModelInfo>> {
  return (await request<Page<ModelInfo>>(`/models?limit=${limit}&offset=${offset}`)).data;
}

export async function getModel(modelId: string): Promise<ModelInfo> {
  return (await request<ModelInfo>(`/models/${encodeURIComponent(modelId)}`)).data;
}

export async function predict(
  modelId: string,
  rows: Record<string, JsonScalar>[],
): Promise<PredictionResult> {
  return (
    await request<PredictionResult>(`/models/${encodeURIComponent(modelId)}/predictions`, {
      method: "POST",
      body: { rows },
    })
  ).data;
}
