import { useState } from "react";
import type { FormEvent } from "react";
import { Link, useParams } from "react-router";

import { getModel, listModels, predict } from "../api/endpoints";
import type { FeatureSchemaEntry, JsonScalar, ModelInfo, PredictionResult } from "../api/types";
import { ChartView } from "../components/charts/ChartView";
import { EmptyState, ErrorMessage, Loading, Notice } from "../components/feedback";
import { useAsync } from "../hooks/useAsync";
import { formatDateTime, formatValue, humanize } from "../utils/format";

function primaryMetric(model: ModelInfo): string {
  const value = model.test_metrics[model.selection_metric];
  return `${model.selection_metric} ${formatValue(value ?? null)}`;
}

export function ModelsPage() {
  const models = useAsync(() => listModels(), []);
  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Models</h1>
          <p className="muted">
            Models trained by prediction jobs. Metrics are measured once, on a held-out test split.
          </p>
        </div>
      </div>
      {models.loading && <Loading />}
      {models.error !== null && <ErrorMessage error={models.error} onRetry={models.reload} />}
      {models.data && models.data.items.length === 0 && (
        <EmptyState title="No models yet">
          Ask a prediction question (for example “predict churn”) on a dataset.
        </EmptyState>
      )}
      {models.data && models.data.items.length > 0 && (
        <div className="table-wrap">
          <table className="list-table">
            <thead>
              <tr>
                <th scope="col">Trained</th>
                <th scope="col">Target</th>
                <th scope="col">Task</th>
                <th scope="col">Model</th>
                <th scope="col">Test metric</th>
              </tr>
            </thead>
            <tbody>
              {models.data.items.map((model) => (
                <tr key={model.model_id}>
                  <td>
                    <Link to={`/models/${model.model_id}`}>{formatDateTime(model.created_at)}</Link>
                  </td>
                  <td>
                    <code>{model.target_column}</code>
                  </td>
                  <td>{model.task_type}</td>
                  <td>{humanize(model.model_family)}</td>
                  <td>{primaryMetric(model)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function ModelDetailPage() {
  const { modelId = "" } = useParams();
  const model = useAsync(() => getModel(modelId), [modelId]);
  if (model.loading) return <Loading />;
  if (model.error !== null) return <ErrorMessage error={model.error} onRetry={model.reload} />;
  if (!model.data) return null;
  const info = model.data;
  const evaluation = info.evaluation;
  const confusion = evaluation.confusion_matrix;
  return (
    <div className="page">
      <nav className="breadcrumbs" aria-label="Breadcrumb">
        <Link to="/models">Models</Link> / <span>{humanize(info.model_family)}</span>
      </nav>
      <div className="page-header">
        <div>
          <h1>
            {humanize(info.model_family)} · <code>{info.target_column}</code>
          </h1>
          <p className="muted small">
            {info.task_type} · trained {formatDateTime(info.created_at)} ·{" "}
            <Link to={`/datasets/${info.dataset_id}`}>dataset</Link> · MLflow run{" "}
            {info.tracking.run_id}
          </p>
        </div>
      </div>
      <div className="grid-2">
        <div className="stack">
          <section className="card">
            <h2>Test metrics</h2>
            <dl className="facts">
              {Object.entries(info.test_metrics).map(([name, value]) => (
                <div key={name}>
                  <dt>{name}</dt>
                  <dd>{formatValue(value)}</dd>
                </div>
              ))}
            </dl>
            <p className="muted small">{evaluation.selection_rule}</p>
            {evaluation.warnings.length > 0 && (
              <Notice kind="warning">
                <ul>
                  {evaluation.warnings.map((warning) => (
                    <li key={warning.code + warning.message}>{warning.message}</li>
                  ))}
                </ul>
              </Notice>
            )}
          </section>
          {confusion && (
            <section className="card">
              <ChartView
                spec={{
                  chart_type: "heatmap",
                  title: "Confusion matrix (test split)",
                  x: "predicted",
                  series: "actual",
                  y: ["count"],
                  sort: null,
                  limit: null,
                  rationale: "actual vs predicted class counts",
                }}
                columns={[
                  { name: "actual", type: "string" },
                  { name: "predicted", type: "string" },
                  { name: "count", type: "integer" },
                ]}
                rows={confusion.labels.flatMap((actual, row) =>
                  confusion.labels.map((predicted, column) => [
                    actual,
                    predicted,
                    confusion.matrix[row]?.[column] ?? 0,
                  ]),
                )}
              />
            </section>
          )}
          {evaluation.feature_importance.length > 0 && (
            <section className="card">
              <ChartView
                spec={{
                  chart_type: "bar",
                  title: "Feature importance (permutation, validation split)",
                  x: "feature",
                  y: ["importance"],
                  series: null,
                  sort: { field: "importance", direction: "desc" },
                  limit: 15,
                  rationale: "drop in macro-F1 / R² when the feature is shuffled",
                }}
                columns={[
                  { name: "feature", type: "string" },
                  { name: "importance", type: "float" },
                ]}
                rows={evaluation.feature_importance.map((item) => [item.feature, item.importance])}
              />
            </section>
          )}
        </div>
        <PredictionForm model={info} />
      </div>
    </div>
  );
}

function parseValue(feature: FeatureSchemaEntry, raw: string): JsonScalar | undefined {
  if (raw.trim() === "") return null; // missing values are imputed as in training
  if (feature.logical_type === "boolean") return raw === "true";
  if (feature.kind === "numeric") {
    const value = Number(raw);
    return Number.isFinite(value) ? value : undefined;
  }
  return raw;
}

function PredictionForm({ model }: { model: ModelInfo }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [invalid, setInvalid] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [result, setResult] = useState<PredictionResult | null>(null);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const row: Record<string, JsonScalar> = {};
    const bad: string[] = [];
    for (const feature of model.feature_schema) {
      const value = parseValue(feature, values[feature.name] ?? "");
      if (value === undefined) bad.push(feature.name);
      else row[feature.name] = value;
    }
    setInvalid(bad);
    if (bad.length) return;
    setBusy(true);
    setError(null);
    try {
      setResult(await predict(model.model_id, [row]));
    } catch (reason) {
      setError(reason);
    } finally {
      setBusy(false);
    }
  };

  const prediction = result?.predictions[0];
  return (
    <form className="card form" onSubmit={submit} aria-label="Predict">
      <h2>Predict</h2>
      <p className="muted small">Enter feature values. Leave a field empty for an unknown value.</p>
      {model.feature_schema.map((feature) => (
        <label key={feature.name}>
          {feature.name} <span className="muted small">({feature.logical_type})</span>
          {feature.logical_type === "boolean" ? (
            <select
              value={values[feature.name] ?? ""}
              onChange={(event) => setValues({ ...values, [feature.name]: event.target.value })}
            >
              <option value="">unknown</option>
              <option value="true">true</option>
              <option value="false">false</option>
            </select>
          ) : (
            <input
              type={feature.kind === "numeric" ? "number" : "text"}
              step="any"
              aria-invalid={invalid.includes(feature.name)}
              value={values[feature.name] ?? ""}
              onChange={(event) => setValues({ ...values, [feature.name]: event.target.value })}
            />
          )}
        </label>
      ))}
      {invalid.length > 0 && (
        <div className="alert alert-error" role="alert">
          Please enter a number for: {invalid.join(", ")}.
        </div>
      )}
      {error !== null && <ErrorMessage error={error} />}
      <button type="submit" className="button primary" disabled={busy}>
        {busy ? "Predicting…" : "Predict"}
      </button>
      {prediction && (
        <div className="prediction" aria-live="polite">
          <span className="metric-label">Predicted {model.target_column}</span>
          <span className="metric-value">{formatValue(prediction.prediction)}</span>
          {prediction.probabilities && (
            <ul className="muted small">
              {Object.entries(prediction.probabilities).map(([label, probability]) => (
                <li key={label}>
                  {label}: {(probability * 100).toFixed(1)}%
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </form>
  );
}
