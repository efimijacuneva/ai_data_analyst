import { Link } from "react-router";

import type {
  LLMCallRecord,
  MetricValues,
  StepRecord,
  WorkflowFailure,
  WorkflowResult,
} from "../api/types";
import { formatCell, formatDuration, formatValue, humanize } from "../utils/format";
import { ChartView } from "./charts/ChartView";
import { DataTable } from "./DataTable";
import { Notice } from "./feedback";

export function ResultView({ result }: { result: WorkflowResult }) {
  const report = result.report_data;
  const analysis = result.analysis_result;
  const ml = result.ml_result;
  // A key metric is a value of one result column; it is shown in that column's unit.
  const unitOf = new Map((analysis?.columns ?? []).map((column) => [column.name, column.unit]));
  return (
    <div className="stack">
      {report && (
        <section className="card question-card" aria-label="Question">
          <p className="question">“{report.question}”</p>
          <p className="muted small">
            <Link to={`/datasets/${report.dataset.dataset_id}`}>{report.dataset.dataset_name}</Link>{" "}
            · version {report.dataset.version_number} · {report.dataset.row_count.toLocaleString()}{" "}
            rows
          </p>
        </section>
      )}

      {report?.narrative && (
        <section className="card" aria-labelledby="summary-heading">
          <h2 id="summary-heading">
            Summary{" "}
            {report.narrative.source === "llm" ? (
              <span
                className="tag tag-ok"
                title="Every number in this text was checked against the computed result"
              >
                grounded in the computed result
              </span>
            ) : (
              <span className="tag" title="Written from the computed facts only">
                fact-only
              </span>
            )}
          </h2>
          <p>{report.narrative.summary}</p>
          {report.narrative.key_points.length > 0 && (
            <ul>
              {report.narrative.key_points.map((point) => (
                <li key={point}>{point}</li>
              ))}
            </ul>
          )}
          {report.narrative.caveats.length > 0 && (
            <p className="muted small">Caveats: {report.narrative.caveats.join(" ")}</p>
          )}
        </section>
      )}

      {report && report.key_metrics.length > 0 && (
        <section aria-label="Key numbers" className="metrics">
          {report.key_metrics.map((metric) => (
            <div className="metric" key={`${metric.label}-${metric.field}`}>
              <span className="metric-value">
                {formatCell(metric.value, unitOf.get(metric.field))}
              </span>
              <span className="metric-label">{metric.label}</span>
              {metric.group && (
                <span className="muted small">
                  {Object.entries(metric.group)
                    .map(([key, value]) => `${key}: ${formatValue(value)}`)
                    .join(", ")}
                </span>
              )}
            </div>
          ))}
        </section>
      )}

      {analysis && (
        <section className="card" aria-labelledby="result-heading">
          <h2 id="result-heading">Result</h2>
          {result.visualization_spec && result.visualization_spec.chart_type !== "table" && (
            <ChartView
              spec={result.visualization_spec}
              columns={analysis.columns}
              rows={analysis.rows}
            />
          )}
          <DataTable
            columns={analysis.columns}
            rows={analysis.rows}
            caption={`${analysis.row_count} rows`}
          />
          {analysis.truncated && (
            <p className="muted small">
              The result was limited to the top {analysis.row_limit} rows by the plan.
            </p>
          )}
        </section>
      )}

      {ml && <MLResultView result={result} />}

      {result.warnings.length > 0 && (
        <Notice kind="warning">
          <ul>
            {result.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </Notice>
      )}

      <ExecutionDetails
        plan={result.analysis_plan ?? result.ml_plan}
        sql={report?.provenance.sql ?? analysis?.query.sql ?? null}
        parameters={report?.provenance.parameters ?? analysis?.query.parameters ?? null}
        steps={result.steps}
        llmCalls={result.llm_calls}
      />
    </div>
  );
}

function MetricsTable({ rows }: { rows: { label: string; metrics: MetricValues }[] }) {
  const names = [...new Set(rows.flatMap((row) => Object.keys(row.metrics)))];
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col" />
            {names.map((name) => (
              <th key={name} scope="col" className="num">
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.label}>
              <th scope="row">{row.label}</th>
              {names.map((name) => (
                <td key={name} className="num">
                  {formatValue(row.metrics[name] ?? null)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function MLResultView({ result }: { result: WorkflowResult }) {
  const ml = result.ml_result;
  if (!ml) return null;
  const evaluation = ml.evaluation;
  return (
    <section className="card stack" aria-labelledby="model-heading">
      <h2 id="model-heading">Model</h2>
      <p>
        <strong>{humanize(evaluation.selected_family)}</strong> predicting{" "}
        <code>{evaluation.target_column}</code> ({evaluation.task_type}) from{" "}
        {evaluation.feature_columns.length} features.{" "}
        <Link to={`/models/${ml.model_id}`}>Open the model</Link>
      </p>
      <p className="muted small">
        {evaluation.selection_rule} · {evaluation.rows_used.toLocaleString()} rows (train{" "}
        {evaluation.split.train}, validation {evaluation.split.validation}, test{" "}
        {evaluation.split.test}) · MLflow run {ml.tracking.run_id}
      </p>
      <h3>Metrics</h3>
      <MetricsTable
        rows={[
          { label: "Selected model (test)", metrics: evaluation.test_metrics },
          {
            label: `Baseline (${evaluation.baseline.strategy}, validation)`,
            metrics: evaluation.baseline.validation_metrics,
          },
          ...evaluation.candidates.map((candidate) => ({
            label: `${humanize(candidate.model_family)} (validation)${candidate.selected ? " ✓" : ""}`,
            metrics: candidate.validation_metrics,
          })),
        ]}
      />
      {evaluation.warnings.length > 0 && (
        <Notice kind="warning">
          <ul>
            {evaluation.warnings.map((warning) => (
              <li key={warning.code + warning.message}>{warning.message}</li>
            ))}
          </ul>
        </Notice>
      )}
      {result.ml_visualizations.map((chart) => (
        <ChartView key={chart.name} spec={chart.spec} columns={chart.columns} rows={chart.rows} />
      ))}
    </section>
  );
}

export function ExecutionDetails({
  plan,
  sql,
  parameters,
  steps,
  llmCalls,
}: {
  plan: Record<string, unknown> | null;
  sql: string | null;
  parameters: Record<string, unknown> | null;
  steps: StepRecord[];
  llmCalls: LLMCallRecord[];
}) {
  return (
    <section className="card" aria-labelledby="details-heading">
      <h2 id="details-heading">How this was computed</h2>
      {plan && (
        <details>
          <summary>Validated plan</summary>
          <pre className="code">{JSON.stringify(plan, null, 2)}</pre>
        </details>
      )}
      {sql && (
        <details>
          <summary>Executed SQL (values are bound parameters)</summary>
          <pre className="code">{sql}</pre>
          {parameters && Object.keys(parameters).length > 0 && (
            <pre className="code">{JSON.stringify(parameters, null, 2)}</pre>
          )}
        </details>
      )}
      {steps.length > 0 && (
        <details>
          <summary>Workflow steps ({steps.length})</summary>
          <ol className="steps">
            {steps.map((step, index) => (
              <li key={`${step.node}-${index}`}>
                {humanize(step.node)} · {step.status} · {formatDuration(step.duration_ms)}
              </li>
            ))}
          </ol>
        </details>
      )}
      {llmCalls.length > 0 && (
        <details>
          <summary>Language model calls ({llmCalls.length})</summary>
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Task</th>
                  <th scope="col">Model</th>
                  <th scope="col" className="num">
                    Attempt
                  </th>
                  <th scope="col">Status</th>
                  <th scope="col" className="num">
                    Tokens
                  </th>
                  <th scope="col" className="num">
                    Latency
                  </th>
                </tr>
              </thead>
              <tbody>
                {llmCalls.map((call, index) => (
                  <tr key={`${call.task}-${index}`}>
                    <td>{call.task}</td>
                    <td>
                      {call.provider}/{call.model}
                    </td>
                    <td className="num">{call.attempt}</td>
                    <td>{call.status === "ok" ? "ok" : (call.error_code ?? "error")}</td>
                    <td className="num">{call.usage.total ?? "–"}</td>
                    <td className="num">{formatDuration(call.latency_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </section>
  );
}

export function FailureView({ failure }: { failure: WorkflowFailure }) {
  return (
    <div className="stack">
      <div className="alert alert-error" role="alert">
        <strong>{failureTitle(failure.code)}</strong>
        <p>{failure.message}</p>
        {failure.node && <p className="muted small">Stopped at: {humanize(failure.node)}</p>}
        {failure.issues.length > 0 && (
          <ul>
            {failure.issues.map((issue) => (
              <li key={`${issue.path}-${issue.code}`}>
                <code>{issue.path}</code>: {issue.message}
              </li>
            ))}
          </ul>
        )}
      </div>
      <ExecutionDetails
        plan={failure.analysis_plan ?? failure.ml_plan}
        sql={null}
        parameters={null}
        steps={failure.steps}
        llmCalls={failure.llm_calls}
      />
    </div>
  );
}

function failureTitle(code: string): string {
  switch (code) {
    case "UNSUPPORTED_REQUEST":
    case "INTENT_NOT_RECOGNIZED":
      return "This question can't be answered from the data";
    case "JOB_TYPE_MISMATCH":
      return "The question doesn't match the chosen job type";
    case "PLANNING_ATTEMPTS_EXHAUSTED":
    case "INVALID_ANALYSIS_PLAN":
    case "INVALID_ML_PLAN":
      return "No valid plan could be made for this dataset";
    case "LLM_SCHEMA_MISMATCH":
    case "LLM_MALFORMED_OUTPUT":
    case "LLM_OUTPUT_TOO_LONG":
      return "The language model's answer could not be used";
    case "JOB_TIMED_OUT":
      return "The job ran out of time";
    default:
      return "The job failed";
  }
}
