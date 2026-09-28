// Pure functions that turn a backend VisualizationSpec + result rows into chart data.
// A spec is declarative data (chart type + column names); nothing in it is executed.

import type { JsonScalar, ResultColumn, VisualizationSpec } from "../../api/types";

export const SUPPORTED_CHARTS = [
  "table",
  "bar",
  "line",
  "scatter",
  "histogram",
  "heatmap",
] as const;
export type SupportedChart = (typeof SUPPORTED_CHARTS)[number];

export const MAX_SERIES = 8;
export const HISTOGRAM_BINS = 20;

export type ChartRecord = Record<string, JsonScalar>;

export function isSupported(chartType: string): chartType is SupportedChart {
  return (SUPPORTED_CHARTS as readonly string[]).includes(chartType);
}

/** Why a spec cannot be drawn with these columns, or null if it can. */
export function specProblem(spec: VisualizationSpec, columns: ResultColumn[]): string | null {
  if (!isSupported(spec.chart_type)) return `Chart type "${spec.chart_type}" is not supported.`;
  const names = new Set(columns.map((column) => column.name));
  const referenced = [spec.x, spec.series, ...spec.y, spec.sort?.field].filter(
    (field): field is string => typeof field === "string",
  );
  const missing = referenced.filter((field) => !names.has(field));
  return missing.length ? `The chart refers to unknown columns: ${missing.join(", ")}.` : null;
}

export function toRecords(columns: ResultColumn[], rows: JsonScalar[][]): ChartRecord[] {
  return rows.map((row) =>
    Object.fromEntries(columns.map((column, index) => [column.name, row[index] ?? null])),
  );
}

function compare(a: JsonScalar, b: JsonScalar): number {
  if (a === b) return 0;
  if (a === null) return 1; // nulls last
  if (b === null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  return String(a).localeCompare(String(b));
}

export function applySortAndLimit(records: ChartRecord[], spec: VisualizationSpec): ChartRecord[] {
  let result = records;
  if (spec.sort) {
    const { field, direction } = spec.sort;
    const sign = direction === "desc" ? -1 : 1;
    result = [...records].sort((a, b) => sign * compare(a[field] ?? null, b[field] ?? null));
  }
  return spec.limit ? result.slice(0, spec.limit) : result;
}

export interface SeriesData {
  data: ChartRecord[];
  keys: string[];
  truncatedSeries: boolean;
}

/** Bar/line data: one record per x value, one key per y field, or per series value. */
export function seriesData(records: ChartRecord[], spec: VisualizationSpec): SeriesData {
  const x = spec.x as string;
  if (!spec.series) {
    return {
      data: records.map((record) => {
        const point: ChartRecord = { [x]: record[x] ?? null };
        for (const y of spec.y) point[y] = record[y] ?? null;
        return point;
      }),
      keys: spec.y,
      truncatedSeries: false,
    };
  }
  const measure = spec.y[0] as string;
  const allSeries: string[] = [];
  for (const record of records) {
    const name = String(record[spec.series] ?? "–");
    if (!allSeries.includes(name)) allSeries.push(name);
  }
  const keys = allSeries.slice(0, MAX_SERIES);
  const byX = new Map<string, ChartRecord>();
  for (const record of records) {
    const name = String(record[spec.series] ?? "–");
    if (!keys.includes(name)) continue;
    const xValue = record[x] ?? null;
    const id = String(xValue);
    const point = byX.get(id) ?? { [x]: xValue };
    point[name] = record[measure] ?? null;
    byX.set(id, point);
  }
  return { data: [...byX.values()], keys, truncatedSeries: allSeries.length > keys.length };
}

export interface Bin {
  bin: string;
  count: number;
}

/** Equal-width bins for display (the values themselves come from the backend). */
export function histogramBins(values: number[], binCount = HISTOGRAM_BINS): Bin[] {
  const finite = values.filter((value) => Number.isFinite(value));
  if (finite.length === 0) return [];
  const min = Math.min(...finite);
  const max = Math.max(...finite);
  if (min === max) return [{ bin: formatEdge(min), count: finite.length }];
  const width = (max - min) / binCount;
  const counts = new Array<number>(binCount).fill(0);
  for (const value of finite) {
    const index = Math.min(binCount - 1, Math.floor((value - min) / width));
    counts[index] = (counts[index] ?? 0) + 1;
  }
  return counts.map((count, index) => ({
    bin: `${formatEdge(min + index * width)} – ${formatEdge(min + (index + 1) * width)}`,
    count,
  }));
}

function formatEdge(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toPrecision(3);
}

export interface HeatmapGrid {
  columns: string[];
  rows: string[];
  value: (row: string, column: string) => number | null;
  max: number;
}

/** Heatmap (e.g. a confusion matrix): rows = series values, columns = x values. */
export function heatmapGrid(records: ChartRecord[], spec: VisualizationSpec): HeatmapGrid {
  const x = spec.x as string;
  const series = spec.series as string;
  const measure = spec.y[0] as string;
  const columns: string[] = [];
  const rows: string[] = [];
  const cells = new Map<string, number | null>();
  let max = 0;
  for (const record of records) {
    const column = String(record[x] ?? "–");
    const row = String(record[series] ?? "–");
    if (!columns.includes(column)) columns.push(column);
    if (!rows.includes(row)) rows.push(row);
    const raw = record[measure];
    const value = typeof raw === "number" ? raw : null;
    if (value !== null) max = Math.max(max, value);
    cells.set(`${row}\u0000${column}`, value);
  }
  return { columns, rows, max, value: (row, column) => cells.get(`${row}\u0000${column}`) ?? null };
}

export function numericValues(records: ChartRecord[], field: string): number[] {
  return records
    .map((record) => record[field])
    .filter((value): value is number => typeof value === "number");
}
