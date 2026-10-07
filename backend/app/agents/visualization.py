"""VisualizationSpec: a validated, declarative description of a chart. Data, not code.

A spec only *names* result columns and picks an allowlisted chart type; it has no
field that could carry JavaScript, a template or a formula, and every field
reference is checked against the actual result columns. Rendering belongs to a client
(there is no server-side rendering).

``plan_visualization`` chooses a spec deterministically from the plan and result.
``plan_ml_visualizations`` maps each chart the ML engine produced (by its
fixed name) to a spec. An LLM never writes a spec; any spec must pass ``validate_spec``.
"""

from collections.abc import Sequence
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.analysis_notes import describe_output
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult, JsonScalar, ResultColumn
from app.services.analysis.types import NUMERIC, TEMPORAL, LogicalType
from app.services.ml.results import ChartName, MLTrainingResult

ChartType = Literal["table", "bar", "line", "scatter", "histogram", "heatmap"]
MAX_Y_FIELDS = 5
MAX_TITLE_LENGTH = 200


class VisualizationError(ValueError):
    """The spec does not fit the result it is meant to display."""


class SortSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    direction: Literal["asc", "desc"]


class VisualizationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chart_type: ChartType
    title: str = Field(max_length=MAX_TITLE_LENGTH)
    x: str | None = None
    y: list[str] = Field(default_factory=list, max_length=MAX_Y_FIELDS)
    series: str | None = None
    sort: SortSpec | None = None
    limit: int | None = Field(default=None, ge=1, le=1000)
    rationale: str = Field(max_length=200, description="Why this chart type was chosen.")

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.chart_type in ("bar", "line") and (self.x is None or not self.y):
            raise ValueError(f"a {self.chart_type} chart needs x and at least one y field")
        if self.chart_type == "scatter" and (self.x is None or len(self.y) != 1):
            raise ValueError("a scatter chart needs x and exactly one y field")
        if self.chart_type == "histogram" and (self.x is None or self.y):
            raise ValueError("a histogram needs x and no y fields")
        if self.chart_type == "heatmap" and (
            self.x is None or self.series is None or len(self.y) != 1
        ):
            raise ValueError("a heatmap needs x, series (rows) and exactly one y (the value)")
        return self


def validate_spec(spec: VisualizationSpec, result: AnalysisResult) -> VisualizationSpec:
    """Check every field reference and type against the result the spec will display."""
    return validate_spec_columns(spec, result.columns)


def validate_spec_columns(
    spec: VisualizationSpec, columns: Sequence[ResultColumn]
) -> VisualizationSpec:
    types = {column.name: column.type for column in columns}
    referenced = [f for f in (spec.x, spec.series, *spec.y) if f is not None]
    if spec.sort is not None:
        referenced.append(spec.sort.field)
    unknown = [f for f in referenced if f not in types]
    if unknown:
        raise VisualizationError(f"unknown result field(s): {', '.join(map(repr, unknown))}")
    numeric_needed = list(spec.y) + (
        [spec.x] if spec.chart_type in ("scatter", "histogram") else []
    )
    not_numeric = [f for f in numeric_needed if f is not None and types[f] not in NUMERIC]
    if not_numeric:
        raise VisualizationError(f"non-numeric field(s) on a numeric axis: {not_numeric}")
    if spec.chart_type == "line" and spec.x is not None and types[spec.x] not in TEMPORAL | NUMERIC:
        raise VisualizationError("a line chart needs a temporal or numeric x axis")
    return spec


def plan_visualization(plan: AnalysisPlan, result: AnalysisResult) -> VisualizationSpec:
    """Deterministic chart choice from the result's shape and types."""
    types: dict[str, LogicalType] = {c.name: c.type for c in result.columns}
    rows = result.row_count

    if rows == 0:
        return _table("No rows matched the analysis.", "empty result")

    if plan.is_aggregate:
        computed = set(plan.value_aliases)  # aggregations, correlation pair counts, measures
        keys = [c.name for c in result.columns if c.name not in computed]
        # Plot what the question asked for: the measures (a share, a growth rate) if the plan
        # computes any, else the aggregations.
        plotted = [m.alias for m in plan.measures] or [a.alias for a in plan.aggregations]
        measures = [alias for alias in plotted if types.get(alias) in NUMERIC]
        if not keys:
            return _table(_title(plan), "single summary row (key figures)")
        if not measures:
            return _table(_title(plan), "no numeric measure to plot")
        x, series = keys[0], keys[1] if len(keys) > 1 else None
        y = measures[:MAX_Y_FIELDS]
        if types[x] in TEMPORAL:
            spec = VisualizationSpec(
                chart_type="line",
                title=_title(plan),
                x=x,
                y=y,
                series=series,
                sort=SortSpec(field=x, direction="asc"),
                limit=rows,
                rationale="measure over a time bucket",
            )
        else:
            spec = VisualizationSpec(
                chart_type="bar",
                title=_title(plan),
                x=x,
                y=y,
                series=series,
                # Keep the plan's explicit ordering; otherwise show the largest first.
                sort=None if plan.order_by else SortSpec(field=y[0], direction="desc"),
                limit=rows,
                rationale="measure compared across categories",
            )
        return validate_spec(spec, result)

    numeric = [c.name for c in result.columns if c.type in NUMERIC]
    if len(numeric) >= 2:
        spec = VisualizationSpec(
            chart_type="scatter",
            title=_clip(f"{numeric[1]} vs {numeric[0]}"),
            x=numeric[0],
            y=[numeric[1]],
            limit=rows,
            rationale="relationship between two numeric columns",
        )
        return validate_spec(spec, result)
    if len(numeric) == 1 and rows >= 10:
        spec = VisualizationSpec(
            chart_type="histogram",
            title=_clip(f"Distribution of {numeric[0]}"),
            x=numeric[0],
            limit=rows,
            rationale="distribution of one numeric column",
        )
        return validate_spec(spec, result)
    return _table(_clip(f"{rows} row(s)"), "row listing")


def _table(title: str, rationale: str) -> VisualizationSpec:
    return VisualizationSpec(chart_type="table", title=_clip(title), rationale=rationale)


def _title(plan: AnalysisPlan) -> str:
    if plan.measures:
        measures = ", ".join(describe_output(plan, m.alias) for m in plan.measures)
    else:
        measures = ", ".join(
            describe_output(plan, a.alias)
            if a.function == "correlation" or a.filters
            else f"{a.function.replace('_', ' ')} of {a.column}"
            if a.column
            else "row count"
            for a in plan.aggregations
        )
    keys = [f"{g.column} ({g.granularity})" if g.granularity else g.column for g in plan.group_by]
    return _clip(f"{measures} by {', '.join(keys)}" if keys else measures)


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TITLE_LENGTH else text[: MAX_TITLE_LENGTH - 1] + "…"


# --- ML charts ----------------------------------------------------------------------------


class MLVisualization(BaseModel):
    """A validated spec plus the (bounded) chart data it displays."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: ChartName
    spec: VisualizationSpec
    columns: list[ResultColumn]
    rows: list[list[JsonScalar]]


def _ml_spec(name: ChartName, title: str, columns: list[ResultColumn]) -> VisualizationSpec:
    fields = [c.name for c in columns]
    if name == "confusion_matrix":
        return VisualizationSpec(
            chart_type="heatmap",
            title=_clip(title),
            x="predicted",
            series="actual",
            y=["count"],
            rationale="actual vs predicted class counts",
        )
    if name == "predicted_vs_actual":
        return VisualizationSpec(
            chart_type="scatter",
            title=_clip(title),
            x="actual",
            y=["predicted"],
            rationale="predictions against true values",
        )
    if name == "residual_distribution":
        return VisualizationSpec(
            chart_type="histogram",
            title=_clip(title),
            x="residual",
            rationale="distribution of prediction errors",
        )
    # metric_comparison, feature_importance: one category axis, one numeric measure.
    return VisualizationSpec(
        chart_type="bar",
        title=_clip(title),
        x=fields[0],
        y=[fields[1]],
        sort=SortSpec(field=fields[1], direction="desc") if name == "feature_importance" else None,
        rationale="measure compared across categories",
    )


def plan_ml_visualizations(result: MLTrainingResult) -> list[MLVisualization]:
    """Every chart the ML engine produced, each with a validated spec (primary first)."""
    order = {
        "confusion_matrix": 0,
        "predicted_vs_actual": 0,
        "metric_comparison": 1,
        "feature_importance": 2,
        "residual_distribution": 3,
    }
    charts = sorted(result.charts, key=lambda c: order[c.name])
    return [
        MLVisualization(
            name=chart.name,
            spec=validate_spec_columns(
                _ml_spec(chart.name, chart.title, chart.columns), chart.columns
            ),
            columns=chart.columns,
            rows=chart.rows,
        )
        for chart in charts
    ]
