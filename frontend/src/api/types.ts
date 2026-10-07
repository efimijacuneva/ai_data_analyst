// Types mirroring the backend's response contracts (backend/app/schemas, app/agents/outcome.py,
// app/services/*/results.py). Only fields the backend actually returns are declared.

export type Uuid = string;
export type IsoDateTime = string;
export type JsonScalar = string | number | boolean | null;

// --- errors -----------------------------------------------------------------------------------

export interface ErrorBody {
  code: string;
  message: string;
  request_id: string | null;
  details: unknown;
}

// --- auth -------------------------------------------------------------------------------------

export interface TokenResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface User {
  id: Uuid;
  email: string;
  is_active: boolean;
  created_at: IsoDateTime;
}

// --- datasets ---------------------------------------------------------------------------------

export type SemanticType =
  "numeric" | "categorical" | "text" | "datetime" | "boolean" | "id" | "other";

export interface NumericStats {
  min: number | null;
  max: number | null;
  mean: number | null;
  median: number | null;
  std: number | null;
  q25: number | null;
  q75: number | null;
}

export interface ColumnProfile {
  name: string;
  dtype: string;
  semantic_type: SemanticType;
  missing_count: number;
  missing_pct: number;
  unique_count: number;
  unique_pct: number;
  is_likely_id: boolean;
  is_potential_target: boolean;
  target_reason?: string | null;
  numeric?: NumericStats | null;
  datetime?: { min: string | null; max: string | null; detected_format?: string | null } | null;
  top_values?: { value: string; count: number }[] | null;
  sample_values: string[];
}

export interface DatasetProfile {
  row_count: number;
  column_count: number;
  sampled: boolean;
  sample_size: number;
  duplicate_row_count: number | null;
  memory_bytes: number;
  columns: ColumnProfile[];
  likely_id_columns: string[];
  likely_datetime_columns: string[];
  potential_target_columns: string[];
  warnings: string[];
}

export interface DatasetVersionSummary {
  id: Uuid;
  version_number: number;
  original_filename: string;
  file_format: "csv" | "xlsx";
  size_bytes: number;
  row_count: number;
  column_count: number;
  profiling_status: "pending" | "completed" | "failed";
  created_at: IsoDateTime;
}

export interface DatasetVersionDetail extends DatasetVersionSummary {
  sha256: string;
  content_type: string;
  parquet_size_bytes: number;
  columns: { name: string; source_name: string; dtype: string }[];
  profile: DatasetProfile | null;
  profiling_error: string | null;
  profiled_at: IsoDateTime | null;
}

export interface Dataset {
  id: Uuid;
  name: string;
  description: string | null;
  created_at: IsoDateTime;
  updated_at: IsoDateTime;
  version_count: number;
  latest_version: DatasetVersionSummary | null;
}

export interface DatasetDetail extends Dataset {
  versions: DatasetVersionSummary[];
  latest_version_detail: DatasetVersionDetail | null;
}

export interface Page<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export interface DatasetUploadResponse {
  dataset: Dataset;
  version: DatasetVersionDetail;
}

// --- jobs -------------------------------------------------------------------------------------

export type JobType = "analysis" | "ml";
export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface Job {
  id: Uuid;
  job_type: JobType;
  status: JobStatus;
  dataset_id: Uuid;
  dataset_version_id: Uuid;
  workflow_id: Uuid;
  retry_count: number;
  cancellation_requested: boolean;
  error_code: string | null;
  error_message: string | null;
  result_available: boolean;
  model_id: Uuid | null;
  mlflow_run_id: string | null;
  created_at: IsoDateTime;
  started_at: IsoDateTime | null;
  completed_at: IsoDateTime | null;
}

export interface ResultColumn {
  name: string;
  type: string;
  /** "percent": the values are percentages computed by the engine (36.3 means 36.3%). */
  unit?: "percent" | null;
}

export interface AnalysisResult {
  columns: ResultColumn[];
  rows: JsonScalar[][];
  row_count: number;
  truncated: boolean;
  row_limit: number;
  query: { sql: string; parameters: Record<string, JsonScalar> };
  execution: {
    dataset_id: Uuid;
    version_id: Uuid;
    version_number: number;
    mode: string;
    duration_ms: number;
  };
}

export type ChartType = "table" | "bar" | "line" | "scatter" | "histogram" | "heatmap";

export interface VisualizationSpec {
  chart_type: ChartType | string; // unknown future types must not break rendering
  title: string;
  x: string | null;
  y: string[];
  series: string | null;
  sort: { field: string; direction: "asc" | "desc" } | null;
  limit: number | null;
  rationale: string;
}

export interface MLVisualization {
  name: string;
  spec: VisualizationSpec;
  columns: ResultColumn[];
  rows: JsonScalar[][];
}

export type MetricValues = Record<string, number | null>;

export interface MLEvaluation {
  task_type: "classification" | "regression";
  target_column: string;
  feature_columns: string[];
  selection_metric: string;
  selection_rule: string;
  rows_total: number;
  rows_used: number;
  rows_dropped: number;
  split: { train: number; validation: number; test: number };
  random_seed: number;
  class_distribution: Record<string, number> | null;
  class_labels: string[] | null;
  baseline: { strategy: string; validation_metrics: MetricValues };
  candidates: {
    model_family: string;
    train_metrics: MetricValues;
    validation_metrics: MetricValues;
    fit_seconds: number;
    selected: boolean;
  }[];
  selected_family: string;
  test_metrics: MetricValues;
  confusion_matrix: { labels: string[]; matrix: number[][] } | null;
  feature_importance: { feature: string; importance: number; std: number }[];
  warnings: { code: string; message: string }[];
}

export interface MLTrainingResult {
  model_id: Uuid;
  dataset_id: Uuid;
  version_id: Uuid;
  version_number: number;
  plan: Record<string, unknown>;
  evaluation: MLEvaluation;
  tracking: { experiment_id: string; run_id: string };
  duration_ms: number;
  created_at: IsoDateTime;
}

export interface KeyMetric {
  label: string;
  value: JsonScalar;
  field: string;
  group: Record<string, JsonScalar> | null;
}

export interface ReportNarrative {
  summary: string;
  key_points: string[];
  caveats: string[];
  source: "llm" | "fact_only";
  grounding: "passed" | "not_applicable";
  llm_attempts: number;
}

export interface ReportData {
  kind: "analysis" | "ml";
  question: string;
  dataset: {
    dataset_id: Uuid;
    dataset_name: string;
    version_id: Uuid;
    version_number: number;
    row_count: number;
    column_count: number;
  };
  key_metrics: KeyMetric[];
  warnings: string[];
  provenance: {
    workflow_id: Uuid;
    planner: string;
    engine: "duckdb" | "scikit-learn";
    analysis_mode: string;
    sql: string | null;
    parameters: Record<string, JsonScalar>;
    model_id: Uuid | null;
    mlflow_run_id: string | null;
    engine_duration_ms: number;
  };
  narrative: ReportNarrative | null;
}

export interface StepRecord {
  node: string;
  status: "ok" | "error";
  duration_ms: number;
}

export interface LLMCallRecord {
  task: string;
  provider: string;
  model: string;
  prompt_version: string;
  attempt: number;
  status: "ok" | "error";
  error_code: string | null;
  latency_ms: number;
  usage: { input: number | null; output: number | null; total: number | null };
}

export interface PlanIssue {
  path: string;
  code: string;
  message: string;
}

export interface WorkflowResult {
  workflow_id: Uuid;
  status: string;
  intent: string | null;
  route: string | null;
  planner: string | null;
  planning_attempts: number;
  analysis_plan: Record<string, unknown> | null;
  validation: { valid: boolean; issues: PlanIssue[]; attempt: number } | null;
  analysis_result: AnalysisResult | null;
  ml_plan: Record<string, unknown> | null;
  ml_result: MLTrainingResult | null;
  ml_visualizations: MLVisualization[];
  visualization_spec: VisualizationSpec | null;
  report_data: ReportData | null;
  warnings: string[];
  steps: StepRecord[];
  llm_calls: LLMCallRecord[];
}

export interface WorkflowFailure {
  workflow_id: Uuid;
  status: string;
  kind: string | null;
  code: string;
  message: string;
  node: string | null;
  issues: PlanIssue[];
  analysis_plan: Record<string, unknown> | null;
  ml_plan: Record<string, unknown> | null;
  steps: StepRecord[];
  llm_calls: LLMCallRecord[];
}

export interface JobResult {
  job: Job;
  outcome: { result: WorkflowResult | null; failure: WorkflowFailure | null } | null;
}

// --- models -----------------------------------------------------------------------------------

export interface FeatureSchemaEntry {
  name: string;
  dtype: string;
  logical_type: string;
  kind: "numeric" | "categorical";
}

export interface ModelInfo {
  model_id: Uuid;
  dataset_id: Uuid;
  version_id: Uuid;
  task_type: "classification" | "regression";
  target_column: string;
  model_family: string;
  selection_metric: string;
  feature_schema: FeatureSchemaEntry[];
  class_labels: string[] | null;
  test_metrics: MetricValues;
  plan: Record<string, unknown>;
  evaluation: MLEvaluation;
  tracking: { experiment_id: string; run_id: string };
  created_at: IsoDateTime;
}

export interface PredictionResult {
  model_id: Uuid;
  task_type: "classification" | "regression";
  target_column: string;
  model_family: string;
  predictions: { prediction: string | number; probabilities?: Record<string, number> | null }[];
}
