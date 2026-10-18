import { describe, expect, it } from "vitest";

import type { ReportData, ReportNarrative, WorkflowResult } from "../api/types";
import { ANALYSIS_RESULT, job, MODEL } from "../test/fixtures";
import { formatCell } from "./format";
import {
  buildMarkdownReport,
  codeBlock,
  inline,
  isReportable,
  reportFilename,
  type ReportableResult,
} from "./report";

const FINISHED = job({ status: "succeeded", completed_at: "2026-10-16T10:55:00Z" });
const BASE_REPORT = ANALYSIS_RESULT.report_data as ReportData;

function reportable(result: WorkflowResult): ReportableResult {
  if (!isReportable(result)) throw new Error("the fixture has no report data");
  return result;
}

function withReport(changes: Partial<ReportData>, result: WorkflowResult = ANALYSIS_RESULT) {
  return reportable({ ...result, report_data: { ...BASE_REPORT, ...changes } });
}

function withNarrative(narrative: ReportNarrative | null) {
  return withReport({ narrative });
}

const ML_RESULT = reportable({
  ...ANALYSIS_RESULT,
  route: "ml",
  analysis_plan: null,
  analysis_result: null,
  visualization_spec: null,
  ml_plan: { task_type: "classification", target_column: "churned" },
  ml_result: {
    model_id: "m-1",
    dataset_id: "d-1",
    version_id: "v-1",
    version_number: 1,
    plan: {},
    evaluation: MODEL.evaluation,
    tracking: { experiment_id: "1", run_id: "run-abc" },
    duration_ms: 1000,
    created_at: "2026-09-27T10:00:00Z",
  },
  report_data: {
    ...BASE_REPORT,
    kind: "ml",
    question: "predict churn",
    key_metrics: [],
    provenance: {
      ...BASE_REPORT.provenance,
      engine: "scikit-learn",
      sql: null,
      model_id: "m-1",
      mlflow_run_id: "run-abc",
    },
  },
});

describe("markdown report", () => {
  it("holds the question, dataset, grounded summary, key numbers, every row and the query", () => {
    const md = buildMarkdownReport(reportable(ANALYSIS_RESULT), FINISHED);

    expect(md.startsWith("# Analysis report\n")).toBe(true);
    expect(md).toContain("**Question:** total revenue by category");
    expect(md).toContain("**Dataset:** sales · version 1 · 1,000 rows · 3 columns");
    expect(md).toContain(
      "*Grounded: every number in this summary was checked against the computed result.*",
    );
    expect(md).toContain("Electronics generated the most revenue.");
    expect(md).toContain("- Highest sum of revenue: 234,820.04 (product\\_category: Electronics).");
    expect(md).toContain(
      "| Highest sum of revenue | 234,820.04 | product\\_category: Electronics |",
    );
    expect(md).toContain(
      "2 rows computed for this question (the analysis result, not the dataset's rows).",
    );
    expect(md).toContain("| product\\_category | revenue |");
    expect(md).toContain("| Electronics | 234,820.04 |\n| Clothing | 148,796.35 |");
    expect(md).toContain(
      '```sql\nSELECT "product_category", sum("revenue") FROM "dataset" GROUP BY 1\n```',
    );
    expect(md).not.toContain("The result was limited");
    expect(md).not.toContain("bound parameters"); // the query has none
    expect(md.trimEnd().endsWith("nothing was recalculated for this report.*")).toBe(true);
  });

  it("lists the query's bound values as JSON, the way the result page shows them", () => {
    const md = buildMarkdownReport(
      withReport({
        provenance: {
          ...BASE_REPORT.provenance,
          sql: 'SELECT … WHERE "region" = $p1 LIMIT $p2',
          parameters: { p1: "Скопје", p2: 6 },
        },
      }),
      FINISHED,
    );

    expect(md).toContain(
      "The values in the query are bound parameters, the constants of the plan. A LIMIT is one " +
        "row above the row limit, only to tell whether rows were cut off.",
    );
    expect(md).toContain('```json\n{\n  "p1": "Скопје",\n  "p2": 6\n}\n```');
  });

  it("formats every value exactly as the result page does, with % for percentages", () => {
    const value = 37.741234;
    const result = reportable({
      ...ANALYSIS_RESULT,
      analysis_result: {
        ...ANALYSIS_RESULT.analysis_result!,
        columns: [
          { name: "category", type: "string" },
          { name: "share", type: "float", unit: "percent" },
          { name: "revenue", type: "float" },
        ],
        rows: [["Electronics", value, 1234567.891234]],
        row_count: 1,
      },
    });

    const md = buildMarkdownReport(result, FINISHED);

    expect(md).toContain(
      `| Electronics | ${formatCell(value, "percent")} | ${formatCell(1234567.891234)} |`,
    );
    expect(formatCell(value, "percent")).toBe("37.74%");
    expect(md).toContain("1 row computed");
  });

  it("labels a fact-only summary as fact-only, never as grounded", () => {
    for (const narrative of [
      {
        ...BASE_REPORT.narrative!,
        source: "fact_only" as const,
        grounding: "not_applicable" as const,
      },
      { ...BASE_REPORT.narrative!, source: "llm" as const, grounding: "not_applicable" as const },
    ]) {
      const md = buildMarkdownReport(withNarrative(narrative), FINISHED);

      expect(md).toContain("*Fact-only summary: written from the computed facts only.*");
      expect(md).not.toContain("Grounded");
    }
  });

  it("says when no summary is available", () => {
    const md = buildMarkdownReport(withNarrative(null), FINISHED);

    expect(md).toContain(
      "*No summary is available for this result; the computed results below are the answer.*",
    );
    expect(md).not.toContain("Grounded");
  });

  it("handles no key numbers, an empty result, missing values and a truncated result", () => {
    const empty = buildMarkdownReport(
      reportable({
        ...withReport({ key_metrics: [] }),
        analysis_result: { ...ANALYSIS_RESULT.analysis_result!, rows: [], row_count: 0 },
      }),
      FINISHED,
    );
    const truncated = buildMarkdownReport(
      reportable({
        ...ANALYSIS_RESULT,
        analysis_result: {
          ...ANALYSIS_RESULT.analysis_result!,
          rows: [[null, null]],
          row_count: 1000,
          truncated: true,
          row_limit: 1000,
        },
      }),
      FINISHED,
    );

    expect(empty).not.toContain("## Key numbers");
    expect(empty).toContain("0 rows computed for this question");
    expect(empty).not.toContain("| product\\_category |");
    expect(truncated).toContain("| – | – |");
    expect(truncated).toContain(
      "**The result was limited to the top 1,000 rows by the plan;** rows beyond the limit " +
        "were not computed and are not in this report.",
    );
  });

  it("escapes text from users, datasets and the model, so nothing becomes markup", () => {
    const hostile = "Revenue | **bold** <script>alert(1)</script> [x](javascript:alert(1))";
    const result = reportable({
      ...withReport({
        question: `${hostile}\n# not a heading`,
        dataset: { ...BASE_REPORT.dataset, dataset_name: "a|b" },
        narrative: { ...BASE_REPORT.narrative!, summary: "# Title\n- not a list", key_points: [] },
        provenance: { ...BASE_REPORT.provenance, sql: "SELECT '```' AS fence" },
      }),
      warnings: ["1. not a numbered list"],
      analysis_result: {
        ...ANALYSIS_RESULT.analysis_result!,
        rows: [["<img src=x onerror=alert(1)>", 1]],
        row_count: 1,
      },
    });

    const md = buildMarkdownReport(result, FINISHED);
    const headings = md.split("\n").filter((line) => /^#+ /.test(line));

    expect(md).not.toMatch(/(^|[^\\])<(script|img|\/script)/m); // every "<" is escaped
    expect(md).toContain("\\<script\\>alert(1)\\</script\\>");
    expect(md).not.toMatch(/[^\\]\]\(javascript/);
    expect(md).toContain("Revenue \\| \\*\\*bold\\*\\*");
    expect(md).toContain("**Dataset:** a\\|b ·");
    expect(md).toContain("\\# Title - not a list");
    expect(md).toContain("- 1\\. not a numbered list");
    expect(md).toContain("| \\<img src=x onerror=alert(1)\\> | 1 |");
    expect(headings.every((line) => !/Title|not a heading/.test(line))).toBe(true);
    expect(md).toContain("````sql\nSELECT '```' AS fence\n````");
  });

  it("keeps Macedonian (Cyrillic) text intact, in the report and the file name", async () => {
    const result = reportable({
      ...withReport({
        question: "Кој регион има највисок приход?",
        dataset: { ...BASE_REPORT.dataset, dataset_name: "Продажба 2025" },
      }),
      analysis_result: {
        ...ANALYSIS_RESULT.analysis_result!,
        rows: [["Скопје", 1.5]],
        row_count: 1,
      },
    });

    const md = buildMarkdownReport(result, FINISHED);
    const bytes = await new Blob([md], { type: "text/markdown;charset=utf-8" }).arrayBuffer();

    expect(md).toContain("**Question:** Кој регион има највисок приход?");
    expect(md).toContain("**Dataset:** Продажба 2025 ·");
    expect(md).toContain("| Скопје | 1.5 |");
    expect(new TextDecoder("utf-8").decode(bytes)).toBe(md); // UTF-8, no loss
    expect(reportFilename(result, FINISHED)).toBe("analysis-report-продажба-2025-2026-10-16.md");
  });

  it("reports a model: metrics, baseline, candidates, confusion matrix and importance", () => {
    const md = buildMarkdownReport(ML_RESULT, FINISHED);

    expect(md.startsWith("# Prediction report\n")).toBe(true);
    expect(md).toContain(
      "**Random forest classifier** predicting churned (classification) from 3 features: " +
        "tenure\\_months, plan, has\\_streaming.",
    );
    expect(md).toContain(
      "Selection rule: highest validation f1\\_macro. 1,000 rows (train 700, validation 150, " +
        "test 150).",
    );
    expect(md).toContain("|  | f1\\_macro | accuracy |");
    expect(md).toContain("| Selected model (test) | 0.81 | 0.86 |");
    expect(md).toContain("| Baseline (most\\_frequent, validation) | 0.41 | – |");
    expect(md).toContain("| Random forest classifier (validation) ✓ | 0.8 | – |");
    expect(md).toContain(
      "| actual \\\\ predicted | No | Yes |\n| --- | --- | --- |\n| No | 100 | 5 |",
    );
    expect(md).toContain("| tenure\\_months | 0.2 | 0.01 |");
    expect(md).toContain("Trained and evaluated by scikit-learn");
    expect(md).not.toContain("## Result");
    expect(md).not.toContain("```sql");
  });

  it("leaves out the confusion matrix of a regression model", () => {
    const regression = reportable({
      ...ML_RESULT,
      ml_result: {
        ...ML_RESULT.ml_result!,
        evaluation: { ...MODEL.evaluation, task_type: "regression", confusion_matrix: null },
      },
    });

    expect(buildMarkdownReport(regression, FINISHED)).not.toContain("Confusion matrix");
  });

  it("exports nothing internal: no ids, model call records, prompts, steps or rejected text", () => {
    const narrative = {
      ...BASE_REPORT.narrative!,
      rejected_issues: [{ kind: "number", text: "a rejected fragment", message: "x" }],
    } as ReportNarrative;
    const analysis = buildMarkdownReport(withNarrative(narrative), FINISHED);
    const prediction = buildMarkdownReport(ML_RESULT, FINISHED);

    for (const md of [analysis, prediction]) {
      for (const internal of [
        "fake-model", // the LLM call records
        "router-v2", // a prompt version
        "orchestrator", // a workflow step
        "w-1", // the workflow id
        "d-1", // the dataset id
        "v-1", // the version id
        "m-1", // the model id
        "run-abc", // the MLflow run id
        "a rejected fragment",
        "aggregations", // the raw plan
      ]) {
        expect(md).not.toContain(internal);
      }
    }
  });

  it("names the file after the job kind, the dataset and the finishing date", () => {
    const named = (dataset_name: string, completed_at: string | null = "2026-10-16T10:55:00Z") =>
      reportFilename(
        withReport({ dataset: { ...BASE_REPORT.dataset, dataset_name } }),
        job({ completed_at }),
      );

    expect(named("Sales Q1")).toBe("analysis-report-sales-q1-2026-10-16.md");
    expect(named('a/b:c*?"<>|d  e\u0007')).toBe("analysis-report-abcd-e-2026-10-16.md");
    expect(named("///")).toBe("analysis-report-2026-10-16.md");
    expect(named("sales", null)).toBe("analysis-report-sales.md");
    expect(named("x".repeat(100))).toBe(`analysis-report-${"x".repeat(60)}-2026-10-16.md`);
    expect(reportFilename(ML_RESULT, FINISHED)).toBe("prediction-report-sales-2026-10-16.md");
  });

  it("escapes inline text and fences code safely", () => {
    expect(inline("multi\nline\ttext")).toBe("multi line text");
    expect(inline("- item")).toBe("\\- item");
    expect(inline("+ item")).toBe("\\+ item");
    expect(inline("12) item")).toBe("12\\) item");
    expect(inline("> quote")).toBe("\\> quote");
    expect(inline("plain text, 3.5 (ok)")).toBe("plain text, 3.5 (ok)");
    expect(codeBlock("a ```` b", "sql")).toBe("`````sql\na ```` b\n`````");
  });
});
