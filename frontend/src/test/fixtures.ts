// Response fixtures shaped exactly like the backend's (see src/api/types.ts).
import type {
  Dataset,
  DatasetDetail,
  DatasetVersionDetail,
  Job,
  JobResult,
  ModelInfo,
  WorkflowResult,
} from "../api/types";

export const USER = {
  id: "u-1",
  email: "analyst@example.com",
  is_active: true,
  created_at: "2026-09-27T10:00:00Z",
};

export const VERSION: DatasetVersionDetail = {
  id: "v-1",
  version_number: 1,
  original_filename: "sales.csv",
  file_format: "csv",
  size_bytes: 2048,
  row_count: 1000,
  column_count: 3,
  profiling_status: "completed",
  created_at: "2026-09-27T10:00:00Z",
  sha256: "a".repeat(64),
  content_type: "text/csv",
  parquet_size_bytes: 1024,
  columns: [
    { name: "product_category", source_name: "Product Category", dtype: "string" },
    { name: "revenue", source_name: "Revenue", dtype: "double" },
  ],
  profile: {
    row_count: 1000,
    column_count: 2,
    sampled: false,
    sample_size: 1000,
    duplicate_row_count: 0,
    memory_bytes: 4096,
    columns: [
      {
        name: "product_category",
        dtype: "string",
        semantic_type: "categorical",
        missing_count: 0,
        missing_pct: 0,
        unique_count: 6,
        unique_pct: 0.6,
        is_likely_id: false,
        is_potential_target: false,
        top_values: [{ value: "Electronics", count: 300 }],
        sample_values: ["Electronics"],
      },
      {
        name: "revenue",
        dtype: "double",
        semantic_type: "numeric",
        missing_count: 5,
        missing_pct: 0.5,
        unique_count: 990,
        unique_pct: 99,
        is_likely_id: false,
        is_potential_target: true,
        target_reason: "numeric outcome",
        numeric: { min: 1, max: 999, mean: 250.5, median: 200, std: 50, q25: 100, q75: 300 },
        sample_values: ["10.5"],
      },
    ],
    likely_id_columns: [],
    likely_datetime_columns: [],
    potential_target_columns: ["revenue"],
    warnings: ["Column revenue has missing values."],
  },
  profiling_error: null,
  profiled_at: "2026-09-27T10:00:01Z",
};

export const DATASET: Dataset = {
  id: "d-1",
  name: "sales",
  description: "Orders 2024-2025",
  created_at: "2026-09-27T10:00:00Z",
  updated_at: "2026-09-27T10:00:00Z",
  version_count: 1,
  latest_version: VERSION,
};

export const DATASET_DETAIL: DatasetDetail = {
  ...DATASET,
  versions: [VERSION],
  latest_version_detail: VERSION,
};

export function job(overrides: Partial<Job> = {}): Job {
  return {
    id: "j-1",
    job_type: "analysis",
    status: "queued",
    dataset_id: "d-1",
    dataset_version_id: "v-1",
    workflow_id: "w-1",
    retry_count: 0,
    cancellation_requested: false,
    error_code: null,
    error_message: null,
    result_available: false,
    model_id: null,
    mlflow_run_id: null,
    created_at: "2026-09-27T10:00:00Z",
    started_at: null,
    completed_at: null,
    ...overrides,
  };
}

export const ANALYSIS_RESULT: WorkflowResult = {
  workflow_id: "w-1",
  status: "succeeded",
  intent: "analysis",
  route: "analysis",
  planner: "llm",
  planning_attempts: 1,
  analysis_plan: {
    group_by: [{ column: "product_category" }],
    aggregations: [{ function: "sum", column: "revenue", alias: "revenue" }],
  },
  validation: { valid: true, issues: [], attempt: 1 },
  analysis_result: {
    columns: [
      { name: "product_category", type: "string" },
      { name: "revenue", type: "float" },
    ],
    rows: [
      ["Electronics", 234820.04],
      ["Clothing", 148796.35],
    ],
    row_count: 2,
    truncated: false,
    row_limit: 1000,
    query: {
      sql: 'SELECT "product_category", sum("revenue") FROM "dataset" GROUP BY 1',
      parameters: {},
    },
    execution: {
      dataset_id: "d-1",
      version_id: "v-1",
      version_number: 1,
      mode: "aggregate",
      duration_ms: 12,
    },
  },
  ml_plan: null,
  ml_result: null,
  ml_visualizations: [],
  visualization_spec: {
    chart_type: "bar",
    title: "sum of revenue by product_category",
    x: "product_category",
    y: ["revenue"],
    series: null,
    sort: { field: "revenue", direction: "desc" },
    limit: 2,
    rationale: "measure compared across categories",
  },
  report_data: {
    kind: "analysis",
    question: "total revenue by category",
    dataset: {
      dataset_id: "d-1",
      dataset_name: "sales",
      version_id: "v-1",
      version_number: 1,
      row_count: 1000,
      column_count: 3,
    },
    key_metrics: [
      {
        label: "Highest sum of revenue",
        value: 234820.04,
        field: "revenue",
        group: { product_category: "Electronics" },
      },
    ],
    warnings: [],
    provenance: {
      workflow_id: "w-1",
      planner: "llm",
      engine: "duckdb",
      analysis_mode: "aggregate",
      sql: 'SELECT "product_category", sum("revenue") FROM "dataset" GROUP BY 1',
      parameters: {},
      model_id: null,
      mlflow_run_id: null,
      engine_duration_ms: 12,
    },
    narrative: {
      summary: "Electronics generated the most revenue.",
      key_points: ["Highest sum of revenue: 234,820.04 (product_category: Electronics)."],
      caveats: [],
      source: "llm",
      grounding: "passed",
      llm_attempts: 1,
    },
  },
  warnings: [],
  steps: [{ node: "orchestrator", status: "ok", duration_ms: 3 }],
  llm_calls: [
    {
      task: "route",
      provider: "fake",
      model: "fake-model",
      prompt_version: "router-v2",
      attempt: 1,
      status: "ok",
      error_code: null,
      latency_ms: 1,
      usage: { input: 100, output: 10, total: 110 },
    },
  ],
};

export function succeededResult(result: WorkflowResult = ANALYSIS_RESULT): JobResult {
  return {
    job: job({ status: "succeeded", result_available: true, completed_at: "2026-09-27T10:00:05Z" }),
    outcome: { result, failure: null },
  };
}

export const MODEL: ModelInfo = {
  model_id: "m-1",
  dataset_id: "d-1",
  version_id: "v-1",
  task_type: "classification",
  target_column: "churned",
  model_family: "random_forest_classifier",
  selection_metric: "f1_macro",
  feature_schema: [
    { name: "tenure_months", dtype: "int64", logical_type: "integer", kind: "numeric" },
    { name: "plan", dtype: "string", logical_type: "string", kind: "categorical" },
    { name: "has_streaming", dtype: "bool", logical_type: "boolean", kind: "categorical" },
  ],
  class_labels: ["No", "Yes"],
  test_metrics: { f1_macro: 0.81, accuracy: 0.86 },
  plan: { task_type: "classification", target_column: "churned" },
  evaluation: {
    task_type: "classification",
    target_column: "churned",
    feature_columns: ["tenure_months", "plan", "has_streaming"],
    selection_metric: "f1_macro",
    selection_rule: "highest validation f1_macro",
    rows_total: 1000,
    rows_used: 1000,
    rows_dropped: 0,
    split: { train: 700, validation: 150, test: 150 },
    random_seed: 42,
    class_distribution: { No: 700, Yes: 300 },
    class_labels: ["No", "Yes"],
    baseline: { strategy: "most_frequent", validation_metrics: { f1_macro: 0.41 } },
    candidates: [
      {
        model_family: "random_forest_classifier",
        train_metrics: {},
        validation_metrics: { f1_macro: 0.8 },
        fit_seconds: 1,
        selected: true,
      },
    ],
    selected_family: "random_forest_classifier",
    test_metrics: { f1_macro: 0.81, accuracy: 0.86 },
    confusion_matrix: {
      labels: ["No", "Yes"],
      matrix: [
        [100, 5],
        [16, 29],
      ],
    },
    feature_importance: [{ feature: "tenure_months", importance: 0.2, std: 0.01 }],
    warnings: [],
  },
  tracking: { experiment_id: "1", run_id: "run-abc" },
  created_at: "2026-09-27T10:00:00Z",
};

export function page<T>(items: T[], total = items.length) {
  return { items, total, limit: 20, offset: 0 };
}
