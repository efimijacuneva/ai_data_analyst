"""ReportData: the structured report.

Everything except ``narrative`` is computed deterministically from the plan and the
engine's result. The narrative (Phase 6) is written from these facts only - by the LLM
report writer, whose text must pass the grounding check (grounding.py), or by the
deterministic fact-only writer - and says which of the two produced it.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.models import DatasetContext, StepRecord
from app.agents.visualization import VisualizationSpec
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult, JsonScalar, ResultColumn
from app.services.analysis.types import NUMERIC

MAX_PREVIEW_ROWS = 20
MAX_KEY_METRICS = 20


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class KeyMetric(_Frozen):
    label: str = Field(max_length=300)
    value: JsonScalar
    field: str
    group: dict[str, JsonScalar] | None = Field(
        default=None, description="The group this value belongs to (grouped analyses)."
    )


class DatasetSummary(_Frozen):
    dataset_id: uuid.UUID
    dataset_name: str
    version_id: uuid.UUID
    version_number: int
    row_count: int
    column_count: int


class ResultSummary(_Frozen):
    columns: list[ResultColumn]
    row_count: int
    truncated: bool
    row_limit: int
    # A bounded preview; the full (already capped) result travels once, in the workflow output.
    preview_rows: list[list[JsonScalar]] = Field(max_length=MAX_PREVIEW_ROWS)


class Provenance(_Frozen):
    workflow_id: uuid.UUID
    request_id: str | None
    planner: str
    engine: Literal["duckdb"] = "duckdb"
    analysis_mode: str
    sql: str
    parameters: dict[str, JsonScalar]
    engine_duration_ms: float
    steps: list[StepRecord]
    generated_at: datetime


class GroundingIssue(_Frozen):
    kind: Literal["number", "date", "category", "unsupported_claim"]
    text: str = Field(max_length=100, description="The offending fragment of generated text.")
    message: str


class ReportNarrative(_Frozen):
    summary: str
    key_points: list[str]
    caveats: list[str]
    source: Literal["llm", "fact_only"]
    # "passed": LLM text verified against the facts. "not_applicable": deterministic text.
    grounding: Literal["passed", "not_applicable"]
    llm_attempts: int = 0
    # Why LLM text was rejected before falling back to the fact-only narrative.
    rejected_issues: list[GroundingIssue] = Field(default_factory=list)


class ReportData(_Frozen):
    question: str
    dataset: DatasetSummary
    plan: AnalysisPlan
    result: ResultSummary
    key_metrics: list[KeyMetric] = Field(max_length=MAX_KEY_METRICS)
    visualization: VisualizationSpec | None
    warnings: list[str]
    provenance: Provenance
    narrative: ReportNarrative | None = None


def build_report_data(
    *,
    question: str,
    context: DatasetContext,
    plan: AnalysisPlan,
    result: AnalysisResult,
    visualization: VisualizationSpec | None,
    warnings: list[str],
    workflow_id: uuid.UUID,
    request_id: str | None,
    planner: str,
    steps: list[StepRecord],
    generated_at: datetime,
) -> ReportData:
    return ReportData(
        question=question,
        dataset=DatasetSummary(
            dataset_id=context.dataset_id,
            dataset_name=context.dataset_name,
            version_id=context.version_id,
            version_number=context.version_number,
            row_count=context.row_count,
            column_count=context.column_count,
        ),
        plan=plan,
        result=ResultSummary(
            columns=result.columns,
            row_count=result.row_count,
            truncated=result.truncated,
            row_limit=result.row_limit,
            preview_rows=result.rows[:MAX_PREVIEW_ROWS],
        ),
        key_metrics=key_metrics(plan, result)[:MAX_KEY_METRICS],
        visualization=visualization,
        warnings=warnings,
        provenance=Provenance(
            workflow_id=workflow_id,
            request_id=request_id,
            planner=planner,
            analysis_mode=result.execution.mode,
            sql=result.query.sql,
            parameters=result.query.parameters,
            engine_duration_ms=result.execution.duration_ms,
            steps=steps,
            generated_at=generated_at,
        ),
    )


def key_metrics(plan: AnalysisPlan, result: AnalysisResult) -> list[KeyMetric]:
    """Deterministic headline facts, each traceable to a result cell."""
    names = [c.name for c in result.columns]
    types = {c.name: c.type for c in result.columns}
    if not plan.is_aggregate:
        return [KeyMetric(label="Rows returned", value=result.row_count, field="row_count")]
    if result.row_count == 0:
        return [KeyMetric(label="Groups returned", value=0, field="row_count")]

    aliases = [a.alias for a in plan.aggregations]
    keys = [n for n in names if n not in aliases]
    if not keys:  # overall aggregates: one row of key figures
        row = result.rows[0]
        return [
            KeyMetric(label=_label(plan, alias), value=row[names.index(alias)], field=alias)
            for alias in aliases
        ]

    metrics = [KeyMetric(label="Groups returned", value=result.row_count, field="row_count")]
    measure = next((a for a in aliases if types[a] in NUMERIC), None)
    if measure is None:
        return metrics
    index = names.index(measure)
    candidates = [row for row in result.rows if isinstance(row[index], int | float)]
    if not candidates:
        return metrics
    for label, pick in (("Highest", max), ("Lowest", min)):
        row = pick(candidates, key=lambda r: r[index])  # type: ignore[arg-type,return-value]
        metrics.append(
            KeyMetric(
                label=f"{label} {_label(plan, measure)}",
                value=row[index],
                field=measure,
                group={k: row[names.index(k)] for k in keys},
            )
        )
    return metrics


def _label(plan: AnalysisPlan, alias: str) -> str:
    aggregation = next(a for a in plan.aggregations if a.alias == alias)
    what = aggregation.column or "rows"
    return f"{aggregation.function.replace('_', ' ')} of {what}"[:300]
