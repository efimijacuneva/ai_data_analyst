// A Markdown report of a finished job, built in the browser from the stored result: nothing is
// recomputed, and every number is formatted exactly as on the result page (formatCell,
// formatValue). It holds what the result page shows the user (question, dataset, summary, key
// numbers, the computed rows or the model evaluation, warnings, the SQL with its bound values),
// never internal ids, LLM call records, workflow steps or the raw plan.

import type { Job, JsonScalar, MetricValues, ReportData, WorkflowResult } from "../api/types";
import { formatCell, formatDateTime, formatValue, humanize } from "./format";

/** A result that can be exported: one with report data (every succeeded job has it). */
export type ReportableResult = WorkflowResult & { report_data: ReportData };

export function isReportable(result: WorkflowResult): result is ReportableResult {
  return result.report_data !== null;
}

// --- Markdown safety --------------------------------------------------------------------------

/** Text from a user, a dataset or the model, safe as inline Markdown: one line, and no
 * character that could start emphasis, code, a link, an image, HTML or a table cell. */
export function inline(text: string): string {
  return text
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[\\`*_[\]<>|~]/g, "\\$&")
    .replace(/^[#+-]/, "\\$&") // a heading or a list item at the line start
    .replace(/^(\d+)([.)])/, "$1\\$2"); // a numbered list item
}

/** A fenced code block whose fence is longer than any backtick run inside the code. */
export function codeBlock(code: string, language: string): string {
  const longest = Math.max(0, ...[...code.matchAll(/`+/g)].map((match) => match[0].length));
  const fence = "`".repeat(Math.max(3, longest + 1));
  return `${fence}${language}\n${code}\n${fence}`;
}

function table(header: string[], rows: string[][]): string {
  const line = (cells: string[]) => `| ${cells.join(" | ")} |`;
  return [line(header), line(header.map(() => "---")), ...rows.map(line)].join("\n");
}

/** A result value as on the result page; text values (from the dataset) are escaped. */
function cell(value: JsonScalar | undefined, unit?: string | null): string {
  const shown = formatCell(value, unit);
  return typeof value === "number" ? shown : inline(shown);
}

// --- sections -------------------------------------------------------------------------------

function summary(report: ReportData): string[] {
  const narrative = report.narrative;
  if (narrative === null) {
    return [
      "*No summary is available for this result; the computed results below are the answer.*",
    ];
  }
  // Grounded as on the result page: model text, which the backend only keeps when it passed the
  // grounding check; the check result is required here as well, so the label never overstates.
  const grounded = narrative.source === "llm" && narrative.grounding === "passed";
  const lines = [
    grounded
      ? "*Grounded: every number in this summary was checked against the computed result.*"
      : "*Fact-only summary: written from the computed facts only.*",
    "",
    inline(narrative.summary),
  ];
  if (narrative.key_points.length > 0) {
    lines.push("", ...narrative.key_points.map((point) => `- ${inline(point)}`));
  }
  if (narrative.caveats.length > 0) {
    lines.push("", `**Caveats:** ${inline(narrative.caveats.join(" "))}`);
  }
  return lines;
}

function keyNumbers(result: ReportableResult): string[] {
  const metrics = result.report_data.key_metrics;
  if (metrics.length === 0) return [];
  const unitOf = new Map(
    (result.analysis_result?.columns ?? []).map((column) => [column.name, column.unit]),
  );
  const group = (values: Record<string, JsonScalar> | null) =>
    values === null
      ? ""
      : inline(
          Object.entries(values)
            .map(([key, value]) => `${key}: ${formatValue(value)}`)
            .join(", "),
        );
  return [
    "## Key numbers",
    "",
    table(
      ["Measure", "Value", "Group"],
      metrics.map((metric) => [
        inline(metric.label),
        cell(metric.value, unitOf.get(metric.field)),
        group(metric.group),
      ]),
    ),
  ];
}

function analysisResult(result: ReportableResult): string[] {
  const analysis = result.analysis_result;
  if (analysis === null) return [];
  const count = analysis.row_count.toLocaleString();
  const lines = [
    "## Result",
    "",
    `${count} ${analysis.row_count === 1 ? "row" : "rows"} computed for this question ` +
      "(the analysis result, not the dataset's rows).",
  ];
  if (analysis.truncated) {
    lines.push(
      "",
      `**The result was limited to the top ${analysis.row_limit.toLocaleString()} rows by the ` +
        "plan;** rows beyond the limit were not computed and are not in this report.",
    );
  }
  if (analysis.rows.length > 0) {
    lines.push(
      "",
      table(
        analysis.columns.map((column) => inline(column.name)),
        analysis.rows.map((row) =>
          analysis.columns.map((column, index) => cell(row[index], column.unit)),
        ),
      ),
    );
  }
  return lines;
}

function metricsTable(rows: { label: string; metrics: MetricValues }[]): string {
  const names = [...new Set(rows.flatMap((row) => Object.keys(row.metrics)))];
  return table(
    ["", ...names.map(inline)],
    rows.map((row) => [
      inline(row.label),
      ...names.map((n) => formatValue(row.metrics[n] ?? null)),
    ]),
  );
}

function modelEvaluation(result: ReportableResult): string[] {
  const ml = result.ml_result;
  if (ml === null) return [];
  const evaluation = ml.evaluation;
  const lines = [
    "## Model",
    "",
    `**${inline(humanize(evaluation.selected_family))}** predicting ` +
      `${inline(evaluation.target_column)} (${evaluation.task_type}) from ` +
      `${evaluation.feature_columns.length} features: ` +
      `${evaluation.feature_columns.map(inline).join(", ")}.`,
    "",
    `Selection rule: ${inline(evaluation.selection_rule)}. ` +
      `${evaluation.rows_used.toLocaleString()} rows ` +
      `(train ${evaluation.split.train}, validation ${evaluation.split.validation}, ` +
      `test ${evaluation.split.test}).`,
    "",
    "### Metrics",
    "",
    metricsTable([
      { label: "Selected model (test)", metrics: evaluation.test_metrics },
      {
        label: `Baseline (${evaluation.baseline.strategy}, validation)`,
        metrics: evaluation.baseline.validation_metrics,
      },
      ...evaluation.candidates.map((candidate) => ({
        label: `${humanize(candidate.model_family)} (validation)${candidate.selected ? " ✓" : ""}`,
        metrics: candidate.validation_metrics,
      })),
    ]),
  ];
  const matrix = evaluation.confusion_matrix;
  if (matrix !== null) {
    lines.push(
      "",
      "### Confusion matrix (test split)",
      "",
      table(
        ["actual \\\\ predicted", ...matrix.labels.map(inline)],
        matrix.labels.map((label, row) => [
          inline(label),
          ...(matrix.matrix[row] ?? []).map((count) => formatValue(count)),
        ]),
      ),
    );
  }
  if (evaluation.feature_importance.length > 0) {
    lines.push(
      "",
      "### Permutation feature importance (validation split)",
      "",
      table(
        ["Feature", "Importance", "Std"],
        evaluation.feature_importance.map((entry) => [
          inline(entry.feature),
          formatValue(entry.importance),
          formatValue(entry.std),
        ]),
      ),
    );
  }
  return lines;
}

function warnings(result: ReportableResult): string[] {
  const evaluationWarnings = result.ml_result?.evaluation.warnings.map((w) => w.message) ?? [];
  const all = [...new Set([...result.warnings, ...evaluationWarnings])];
  if (all.length === 0) return [];
  return ["## Warnings", "", ...all.map((warning) => `- ${inline(warning)}`)];
}

function method(result: ReportableResult): string[] {
  const provenance = result.report_data.provenance;
  if (provenance.engine === "scikit-learn") {
    return [
      "## How this was computed",
      "",
      "Trained and evaluated by scikit-learn from a validated plan; the test split was used " +
        "once, for the selected model.",
    ];
  }
  // The same query and bound values as the result page's "Executed SQL" (the plan's constants:
  // values from the question, never data rows or credentials).
  const sql = provenance.sql ?? result.analysis_result?.query.sql ?? null;
  const parameters = provenance.parameters;
  const lines = ["## How this was computed", "", "Computed by DuckDB from a validated plan."];
  if (sql) lines.push("", codeBlock(sql, "sql"));
  if (Object.keys(parameters).length > 0) {
    lines.push(
      "",
      "The values in the query are bound parameters, the constants of the plan. A LIMIT is one " +
        "row above the row limit, only to tell whether rows were cut off.",
      "",
      codeBlock(JSON.stringify(parameters, null, 2), "json"),
    );
  }
  return lines;
}

// --- the report -----------------------------------------------------------------------------

export function buildMarkdownReport(result: ReportableResult, job: Job): string {
  const report = result.report_data;
  const dataset = report.dataset;
  const header = [
    `# ${report.kind === "ml" ? "Prediction" : "Analysis"} report`,
    "",
    `**Question:** ${inline(report.question)}`,
    "",
    `**Dataset:** ${inline(dataset.dataset_name)} · version ${dataset.version_number} · ` +
      `${dataset.row_count.toLocaleString()} rows · ${dataset.column_count} columns`,
  ];
  if (job.completed_at) header.push("", `**Finished:** ${formatDateTime(job.completed_at)}`);
  const sections = [
    header,
    ["## Summary", "", ...summary(report)],
    keyNumbers(result),
    analysisResult(result),
    modelEvaluation(result),
    warnings(result),
    method(result),
    [
      "---",
      "",
      "*Exported from AI Data Analyst. Every number comes from the computed result; nothing " +
        "was recalculated for this report.*",
    ],
  ];
  return `${sections
    .filter((lines) => lines.length > 0)
    .map((lines) => lines.join("\n"))
    .join("\n\n")}\n`;
}

/** e.g. "analysis-report-sales-2026-10-16.md"; Unicode letters (Cyrillic) are kept, characters
 * a filename cannot hold are dropped. */
export function reportFilename(result: ReportableResult, job: Job): string {
  const kind = result.report_data.kind === "ml" ? "prediction" : "analysis";
  const name = result.report_data.dataset.dataset_name
    .normalize("NFC")
    .replace(/[\\/:*?"<>|\p{Cc}]/gu, "")
    .trim()
    .replace(/\s+/g, "-")
    .replace(/^[.-]+|[.-]+$/g, "")
    .toLocaleLowerCase()
    .slice(0, 60);
  const date = /^\d{4}-\d{2}-\d{2}/.exec(job.completed_at ?? "")?.[0];
  return `${[`${kind}-report`, name, date].filter(Boolean).join("-")}.md`;
}
