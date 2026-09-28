import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { ResultColumn, VisualizationSpec } from "../../api/types";
import { ChartView } from "./ChartView";
import {
  applySortAndLimit,
  heatmapGrid,
  histogramBins,
  MAX_SERIES,
  seriesData,
  specProblem,
  toRecords,
} from "./chartData";

const COLUMNS: ResultColumn[] = [
  { name: "month", type: "date" },
  { name: "region", type: "string" },
  { name: "revenue", type: "float" },
];
const ROWS = [
  ["2024-02", "North", 20],
  ["2024-01", "North", 10],
  ["2024-01", "South", 5],
];

function spec(overrides: Partial<VisualizationSpec>): VisualizationSpec {
  return {
    chart_type: "bar",
    title: "Revenue",
    x: "month",
    y: ["revenue"],
    series: null,
    sort: null,
    limit: null,
    rationale: "test",
    ...overrides,
  };
}

describe("chart data", () => {
  it("sorts and limits as the spec says", () => {
    const records = toRecords(COLUMNS, ROWS);
    const sorted = applySortAndLimit(
      records,
      spec({ sort: { field: "revenue", direction: "desc" }, limit: 2 }),
    );

    expect(sorted.map((record) => record.revenue)).toEqual([20, 10]);
  });

  it("pivots a series column into one key per series value", () => {
    const { data, keys } = seriesData(toRecords(COLUMNS, ROWS), spec({ series: "region" }));

    expect(keys).toEqual(["North", "South"]);
    expect(data).toEqual([
      { month: "2024-02", North: 20 },
      { month: "2024-01", North: 10, South: 5 },
    ]);
  });

  it("caps the number of series", () => {
    const rows = Array.from({ length: MAX_SERIES + 3 }, (_, index) => [
      "2024-01",
      `r${index}`,
      index,
    ]);
    const result = seriesData(toRecords(COLUMNS, rows), spec({ series: "region" }));

    expect(result.keys).toHaveLength(MAX_SERIES);
    expect(result.truncatedSeries).toBe(true);
  });

  it("bins histogram values without losing any", () => {
    const bins = histogramBins([1, 2, 2, 3, 10], 3);

    expect(bins.reduce((total, bin) => total + bin.count, 0)).toBe(5);
    expect(histogramBins([])).toEqual([]);
    expect(histogramBins([4, 4])).toEqual([{ bin: "4", count: 2 }]);
  });

  it("builds a heatmap grid", () => {
    const grid = heatmapGrid(
      toRecords(
        [
          { name: "actual", type: "string" },
          { name: "predicted", type: "string" },
          { name: "count", type: "integer" },
        ],
        [
          ["No", "No", 9],
          ["No", "Yes", 1],
        ],
      ),
      spec({ chart_type: "heatmap", x: "predicted", series: "actual", y: ["count"] }),
    );

    expect(grid.rows).toEqual(["No"]);
    expect(grid.columns).toEqual(["No", "Yes"]);
    expect(grid.value("No", "Yes")).toBe(1);
    expect(grid.max).toBe(9);
  });

  it("rejects unknown chart types and unknown columns", () => {
    expect(specProblem(spec({ chart_type: "pie" }), COLUMNS)).toContain('"pie" is not supported');
    expect(specProblem(spec({ y: ["profit"] }), COLUMNS)).toContain("profit");
    expect(specProblem(spec({}), COLUMNS)).toBeNull();
  });
});

describe("ChartView", () => {
  it("renders a bar chart from a backend spec", () => {
    const { container } = render(<ChartView spec={spec({})} columns={COLUMNS} rows={ROWS} />);

    expect(screen.getByText("Revenue")).toBeInTheDocument();
    expect(container.querySelector(".recharts-wrapper")).not.toBeNull();
  });

  it("renders a heatmap as a readable table", () => {
    render(
      <ChartView
        spec={spec({ chart_type: "heatmap", x: "region", series: "month", y: ["revenue"] })}
        columns={COLUMNS}
        rows={ROWS}
      />,
    );

    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "20" })).toBeInTheDocument();
  });

  it("degrades to a message for an unsupported chart type instead of crashing", () => {
    render(<ChartView spec={spec({ chart_type: "sankey" })} columns={COLUMNS} rows={ROWS} />);

    expect(screen.getByRole("note")).toHaveTextContent('Chart type "sankey" is not supported');
  });

  it("never interprets spec text as markup", () => {
    const { container } = render(
      <ChartView
        spec={spec({ title: "<img src=x onerror=alert(1)>" })}
        columns={COLUMNS}
        rows={ROWS}
      />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
  });
});
