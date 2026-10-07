import type { JobStatus, JsonScalar } from "../api/types";

const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 4 });
// Computed shares and growth rates: two decimals read as a percentage (36.34%).
const percentResult = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "–";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : dateTime.format(date);
}

export function formatValue(value: JsonScalar | undefined): string {
  if (value === null || value === undefined) return "–";
  if (typeof value === "number") return number.format(value);
  if (typeof value === "boolean") return value ? "true" : "false";
  return value;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${units[unit]}`;
}

export function formatPercent(value: number): string {
  return `${number.format(value)}%`;
}

/** A result value in its column's unit: percentages get a % sign, everything else as is. */
export function formatCell(value: JsonScalar | undefined, unit?: string | null): string {
  if (unit === "percent" && typeof value === "number") return `${percentResult.format(value)}%`;
  return formatValue(value);
}

export function formatDuration(ms: number): string {
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`;
}

export function humanize(identifier: string): string {
  const text = identifier.replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export const TERMINAL_STATUSES: readonly JobStatus[] = ["succeeded", "failed", "cancelled"];

export function isTerminal(status: JobStatus): boolean {
  return TERMINAL_STATUSES.includes(status);
}

export function isCancellable(status: JobStatus): boolean {
  return status === "queued" || status === "running";
}
