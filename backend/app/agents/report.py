"""ReportData: the structured report.

Everything except ``narrative`` is computed deterministically: from the plan and the
engine's result (``kind="analysis"``), or from the ML engine's evaluation
(``kind="ml"``: task, selected model, metrics, baseline, warnings). The
narrative is written from these facts only - by the LLM report writer, whose
text must pass the grounding check (grounding.py), or by the deterministic fact-only
writer - and says which of the two produced it.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.analysis_notes import correlation_strength, describe_output
from app.agents.models import DatasetContext, StepRecord
from app.agents.visualization import VisualizationSpec
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult, JsonScalar, ResultColumn
from app.services.analysis.types import NUMERIC
from app.services.ml.plan import ModelFamily, SelectionMetric, TaskType
from app.services.ml.results import (
    FeatureImportance,
    MetricValues,
    MLTrainingResult,
    SplitCounts,
)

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
    engine: Literal["duckdb", "scikit-learn"] = "duckdb"
    analysis_mode: str
    sql: str | None = None  # analysis only
    parameters: dict[str, JsonScalar] = Field(default_factory=dict)
    model_id: uuid.UUID | None = None  # ML only: the owner-scoped model reference
    mlflow_run_id: str | None = None  # ML only
    engine_duration_ms: float
    steps: list[StepRecord]
    generated_at: datetime


class GroundingIssue(_Frozen):
    kind: Literal["number", "date", "category", "unsupported_claim"]
    text: str = Field(max_length=100, description="The offending fragment of generated text.")
    message: str


class OutputIssue(_Frozen):
    """Why a model answer was unusable: where and which rule, never the answer's content.

    ``path`` names only fields of the expected structure and list positions (anything else,
    such as a key the model invented, is ``*``); ``code`` is a validation error type
    (``too_long``, ``missing``, ``malformed_json``, ...).
    """

    attempt: int = Field(ge=1)
    path: str = Field(max_length=100)
    code: str = Field(max_length=64)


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
    # Answers rejected as unusable (wrong structure, invalid JSON, too long), per attempt.
    rejected_output_issues: list[OutputIssue] = Field(default_factory=list)


MAX_TOP_FEATURES = 10


class MLCandidateFact(_Frozen):
    model_family: ModelFamily
    validation_metrics: MetricValues


class MLReportFacts(_Frozen):
    task_type: TaskType
    target_column: str
    feature_columns: list[str]
    rows_used: int
    rows_dropped: int
    split: SplitCounts
    candidate_count: int
    candidates: list[MLCandidateFact]
    selection_metric: SelectionMetric
    selection_rule: str
    selected_family: ModelFamily
    baseline_validation_metrics: MetricValues
    test_metrics: MetricValues
    class_distribution: dict[str, int] | None
    top_features: list[FeatureImportance] = Field(max_length=MAX_TOP_FEATURES)
    warnings: list[str]


class ReportData(_Frozen):
    kind: Literal["analysis", "ml"] = "analysis"
    question: str
    dataset: DatasetSummary
    plan: AnalysisPlan | None  # analysis only
    result: ResultSummary | None  # analysis only
    ml: MLReportFacts | None = None  # ML only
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

    values = [alias for alias in plan.value_aliases if alias in names]
    keys = [n for n in names if n not in values]
    correlations = {a.alias for a in plan.aggregations if a.function == "correlation"}
    if not keys:  # overall aggregates: one row of key figures
        row = result.rows[0]
        figures: list[KeyMetric] = []
        for alias in values:
            value = row[names.index(alias)]
            figures.append(KeyMetric(label=_label(plan, alias), value=value, field=alias))
            if alias in correlations:
                figures.append(
                    KeyMetric(
                        label=f"Strength of the {_label(plan, alias)}"[:300],
                        value=correlation_strength(value),
                        field=alias,
                    )
                )
        return figures

    metrics = [KeyMetric(label="Groups returned", value=result.row_count, field="row_count")]
    # The headline value: the first measure if the plan computes one (a share, a growth
    # rate), else the first numeric aggregation, as before.
    candidates_first = [m.alias for m in plan.measures] or [a.alias for a in plan.aggregations]
    measure = next((a for a in candidates_first if a in types and types[a] in NUMERIC), None)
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
                label=f"{label} {_label(plan, measure)}"[:300],
                value=row[index],
                field=measure,
                group={k: row[names.index(k)] for k in keys},
            )
        )
    return metrics


def _label(plan: AnalysisPlan, alias: str) -> str:
    return describe_output(plan, alias)


# --- ML reports ----------------------------------------------------------------------------


def build_ml_report_data(
    *,
    question: str,
    context: DatasetContext,
    result: MLTrainingResult,
    visualization: VisualizationSpec | None,
    warnings: list[str],
    workflow_id: uuid.UUID,
    request_id: str | None,
    planner: str,
    steps: list[StepRecord],
    generated_at: datetime,
) -> ReportData:
    evaluation = result.evaluation
    return ReportData(
        kind="ml",
        question=question,
        dataset=DatasetSummary(
            dataset_id=context.dataset_id,
            dataset_name=context.dataset_name,
            version_id=result.version_id,
            version_number=result.version_number,
            row_count=context.row_count,
            column_count=context.column_count,
        ),
        plan=None,
        result=None,
        ml=MLReportFacts(
            task_type=evaluation.task_type,
            target_column=evaluation.target_column,
            feature_columns=evaluation.feature_columns,
            rows_used=evaluation.rows_used,
            rows_dropped=evaluation.rows_dropped,
            split=evaluation.split,
            candidate_count=len(evaluation.candidates),
            candidates=[
                MLCandidateFact(
                    model_family=c.model_family, validation_metrics=c.validation_metrics
                )
                for c in evaluation.candidates
            ],
            selection_metric=evaluation.selection_metric,
            selection_rule=evaluation.selection_rule,
            selected_family=evaluation.selected_family,
            baseline_validation_metrics=evaluation.baseline.validation_metrics,
            test_metrics=evaluation.test_metrics,
            class_distribution=evaluation.class_distribution,
            top_features=evaluation.feature_importance[:MAX_TOP_FEATURES],
            warnings=[w.message for w in evaluation.warnings],
        ),
        key_metrics=ml_key_metrics(result)[:MAX_KEY_METRICS],
        visualization=visualization,
        warnings=warnings + [w.message for w in evaluation.warnings],
        provenance=Provenance(
            workflow_id=workflow_id,
            request_id=request_id,
            planner=planner,
            engine="scikit-learn",
            analysis_mode=evaluation.task_type,
            model_id=result.model_id,
            mlflow_run_id=result.tracking.run_id,
            engine_duration_ms=result.duration_ms,
            steps=steps,
            generated_at=generated_at,
        ),
    )


def ml_key_metrics(result: MLTrainingResult) -> list[KeyMetric]:
    """Headline facts of a training run, each traceable to the stored evaluation."""
    evaluation = result.evaluation
    metric = evaluation.selection_metric
    chosen = next(c for c in evaluation.candidates if c.selected)
    metrics = [
        KeyMetric(
            label="Selected model family",
            value=evaluation.selected_family,
            field="selected_family",
        ),
        KeyMetric(
            label=f"Validation {metric} of the selected model",
            value=chosen.validation_metrics.get(metric),
            field=f"validation_{metric}",
        ),
        KeyMetric(
            label=f"Baseline validation {metric}",
            value=evaluation.baseline.validation_metrics.get(metric),
            field=f"baseline_validation_{metric}",
        ),
    ]
    metrics.extend(
        KeyMetric(label=f"Test {name}", value=value, field=f"test_{name}")
        for name, value in evaluation.test_metrics.items()
        if value is not None
    )
    metrics.append(KeyMetric(label="Rows used", value=evaluation.rows_used, field="rows_used"))
    return metrics
