import { Component } from "react";
import type { ReactNode } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { JsonScalar, ResultColumn, VisualizationSpec } from "../../api/types";
import { formatValue } from "../../utils/format";
import { DataTable } from "../DataTable";
import {
  applySortAndLimit,
  heatmapGrid,
  histogramBins,
  numericValues,
  seriesData,
  specProblem,
  toRecords,
} from "./chartData";

const COLORS = [
  "#2563eb",
  "#0f766e",
  "#b45309",
  "#7c3aed",
  "#be123c",
  "#15803d",
  "#475569",
  "#c2410c",
];
const HEIGHT = 320;

interface Props {
  spec: VisualizationSpec;
  columns: ResultColumn[];
  rows: JsonScalar[][];
}

/** Renders a backend VisualizationSpec. Unsupported or inconsistent specs degrade to a
 * message; a rendering error never takes the rest of the page down. */
export function ChartView({ spec, columns, rows }: Props) {
  const problem = specProblem(spec, columns);
  return (
    <figure className="chart">
      <figcaption>
        <strong>{spec.title}</strong>
        {spec.rationale && <span className="muted small"> · {spec.rationale}</span>}
      </figcaption>
      {problem ? (
        <p className="alert alert-info" role="note">
          This chart can't be displayed: {problem} The data is shown in the table.
        </p>
      ) : (
        <ChartBoundary>
          <ChartBody spec={spec} columns={columns} rows={rows} />
        </ChartBoundary>
      )}
    </figure>
  );
}

function ChartBody({ spec, columns, rows }: Props) {
  const records = applySortAndLimit(toRecords(columns, rows), spec);
  if (records.length === 0) return <p className="muted">No data to plot.</p>;
  const x = spec.x ?? "";

  switch (spec.chart_type) {
    case "table":
      return <DataTable columns={columns} rows={rows.slice(0, spec.limit ?? rows.length)} />;
    case "bar":
    case "line": {
      const { data, keys, truncatedSeries } = seriesData(records, spec);
      const Chart = spec.chart_type === "bar" ? BarChart : LineChart;
      return (
        <>
          <ResponsiveContainer
            width="100%"
            height={HEIGHT}
            initialDimension={{ width: 800, height: HEIGHT }}
          >
            <Chart data={data} margin={{ top: 8, right: 16, bottom: 8, left: 8 }}>
              <CartesianGrid strokeDasharray="3 3" />
              <XAxis dataKey={x} tickFormatter={(value) => formatValue(value as JsonScalar)} />
              <YAxis tickFormatter={(value) => formatValue(value as JsonScalar)} />
              <Tooltip formatter={(value) => formatValue(value as JsonScalar)} />
              {keys.length > 1 && <Legend />}
              {keys.map((key, index) =>
                spec.chart_type === "bar" ? (
                  <Bar
                    key={key}
                    dataKey={key}
                    fill={COLORS[index % COLORS.length]}
                    isAnimationActive={false}
                  />
                ) : (
                  <Line
                    key={key}
                    type="monotone"
                    dataKey={key}
                    stroke={COLORS[index % COLORS.length]}
                    dot={false}
                    connectNulls={false}
                    isAnimationActive={false}
                  />
                ),
              )}
            </Chart>
          </ResponsiveContainer>
          {truncatedSeries && <p className="muted small">Only the first series are shown.</p>}
        </>
      );
    }
    case "scatter": {
      const y = spec.y[0] ?? "";
      const points = records
        .filter((record) => typeof record[x] === "number" && typeof record[y] === "number")
        .map((record) => ({ [x]: record[x], [y]: record[y] }));
      return (
        <ResponsiveContainer
          width="100%"
          height={HEIGHT}
          initialDimension={{ width: 800, height: HEIGHT }}
        >
          <ScatterChart margin={{ top: 8, right: 16, bottom: 8, left: 8 }}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis type="number" dataKey={x} name={x} />
            <YAxis type="number" dataKey={y} name={y} />
            <Tooltip formatter={(value) => formatValue(value as JsonScalar)} />
            <Scatter data={points} fill={COLORS[0]} isAnimationActive={false} />
          </ScatterChart>
        </ResponsiveContainer>
      );
    }
    case "histogram": {
      const bins = histogramBins(numericValues(records, x));
      return (
        <ResponsiveContainer
          width="100%"
          height={HEIGHT}
          initialDimension={{ width: 800, height: HEIGHT }}
        >
          <BarChart data={bins} margin={{ top: 8, right: 16, bottom: 8, left: 8 }}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis dataKey="bin" hide />
            <YAxis allowDecimals={false} />
            <Tooltip />
            <Bar dataKey="count" name="count" fill={COLORS[0]} isAnimationActive={false} />
          </BarChart>
        </ResponsiveContainer>
      );
    }
    case "heatmap":
      return <Heatmap spec={spec} records={records} />;
    default:
      return null; // unreachable: specProblem() rejects unsupported types
  }
}

function Heatmap({
  spec,
  records,
}: {
  spec: VisualizationSpec;
  records: ReturnType<typeof toRecords>;
}) {
  const grid = heatmapGrid(records, spec);
  return (
    <div className="table-wrap">
      <table className="heatmap">
        <thead>
          <tr>
            <th scope="col">
              {spec.series} \ {spec.x}
            </th>
            {grid.columns.map((column) => (
              <th key={column} scope="col">
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {grid.rows.map((row) => (
            <tr key={row}>
              <th scope="row">{row}</th>
              {grid.columns.map((column) => {
                const value = grid.value(row, column);
                const intensity = value !== null && grid.max > 0 ? value / grid.max : 0;
                return (
                  <td
                    key={column}
                    className="num"
                    style={{
                      backgroundColor: `rgba(37, 99, 235, ${(0.08 + 0.72 * intensity).toFixed(2)})`,
                    }}
                  >
                    {formatValue(value)}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

class ChartBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  override render() {
    if (this.state.failed) {
      return (
        <p className="alert alert-info" role="note">
          This chart could not be drawn. The data is shown in the table.
        </p>
      );
    }
    return this.props.children;
  }
}
