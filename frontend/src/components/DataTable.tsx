import type { JsonScalar, ResultColumn } from "../api/types";
import { formatCell } from "../utils/format";

interface Props {
  columns: ResultColumn[];
  rows: JsonScalar[][];
  caption?: string;
  maxRows?: number;
}

const NUMERIC = new Set(["integer", "float", "decimal"]);

/** A computed result table. Values are rendered as text, never as markup. */
export function DataTable({ columns, rows, caption, maxRows = 200 }: Props) {
  const shown = rows.slice(0, maxRows);
  return (
    <div className="table-wrap">
      <table className="data-table">
        {caption && <caption>{caption}</caption>}
        <thead>
          <tr>
            {columns.map((column) => (
              <th
                key={column.name}
                scope="col"
                className={NUMERIC.has(column.type) ? "num" : undefined}
              >
                {column.name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {columns.map((column, index) => (
                <td key={column.name} className={NUMERIC.has(column.type) ? "num" : undefined}>
                  {formatCell(row[index], column.unit)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length > shown.length && (
        <p className="muted small">
          Showing the first {shown.length} of {rows.length} rows.
        </p>
      )}
    </div>
  );
}
