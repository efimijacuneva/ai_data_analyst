"""Tool boundaries: the only operations the agent layer (and, from Phase 6, an LLM) may use.

Every tool has a typed input and output model. Security properties:

* **Owner-bound.** Tools are constructed per request with the authenticated user's id;
  no tool input has a user field, so a planner can never choose whose data to read.
* **No SQL, no code.** The execution tool accepts an ``AnalysisPlan`` only and runs it
  through the Phase 4 ``AnalysisEngine`` (compiler + sandboxed DuckDB); the ML training
  tool accepts an ``MLPlan`` only and runs it through the Phase 7 ``MLService``
  (allowlisted scikit-learn pipelines). Nothing here imports DuckDB, pyarrow, storage,
  the compiler or scikit-learn (enforced by architecture tests).
* **Bounded outputs.** Dataset context is metadata plus a few frequent values per column,
  never rows. Analysis results are capped by the engine's row/column limits.
"""

import uuid
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from app.agents.models import (
    MAX_CONTEXT_VALUE_LENGTH,
    MAX_TOP_VALUES,
    ColumnContext,
    DatasetContext,
)
from app.agents.report import ReportData
from app.agents.visualization import VisualizationSpec
from app.schemas.datasets import ColumnProfile, DatasetVersionDetail
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult
from app.services.analysis.service import AnalysisEngine
from app.services.analysis.types import logical_type_from_arrow
from app.services.datasets import DatasetService
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLTrainingResult
from app.services.ml.service import MLService

# --- typed inputs -------------------------------------------------------------------------


class DatasetContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_id: uuid.UUID
    version_id: uuid.UUID | None = None  # None: latest version


class AnalysisExecutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_id: uuid.UUID
    version_id: uuid.UUID  # always pinned to the version the plan was validated against
    plan: AnalysisPlan


class MLTrainingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_id: uuid.UUID
    version_id: uuid.UUID  # pinned to the version the plan was validated against
    plan: MLPlan
    workflow_id: uuid.UUID | None = None


class VisualizationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan: AnalysisPlan
    result: AnalysisResult


class ReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question: str
    context: DatasetContext
    plan: AnalysisPlan
    result: AnalysisResult
    visualization: VisualizationSpec | None


# --- protocols the graph depends on ---------------------------------------------------------


class DatasetContextTool(Protocol):
    def __call__(self, request: DatasetContextInput) -> DatasetContext: ...


class AnalysisExecutionTool(Protocol):
    def __call__(self, request: AnalysisExecutionInput) -> AnalysisResult: ...


class MLTrainingTool(Protocol):
    def __call__(self, request: MLTrainingInput) -> MLTrainingResult: ...


# --- implementations over the existing services --------------------------------------------


class ServiceDatasetContextTool:
    name = "get_dataset_context"
    description = "Schema and profile summary of a dataset version (no rows)."

    def __init__(self, datasets: DatasetService, owner_id: uuid.UUID) -> None:
        self._datasets = datasets
        self._owner_id = owner_id

    def __call__(self, request: DatasetContextInput) -> DatasetContext:
        # Owner-scoped lookups: another user's dataset is DatasetNotFoundError (404).
        dataset = self._datasets.get(self._owner_id, request.dataset_id)
        if request.version_id is None:
            version = dataset.latest_version_detail
            assert version is not None  # noqa: S101 - every dataset has >= 1 version
        else:
            version = self._datasets.get_version(
                self._owner_id, request.dataset_id, request.version_id
            )
        return build_dataset_context(request.dataset_id, dataset.name, version)


class EngineAnalysisExecutionTool:
    name = "execute_analysis_plan"
    description = "Run a validated AnalysisPlan with the deterministic engine."

    def __init__(self, engine: AnalysisEngine, owner_id: uuid.UUID) -> None:
        self._engine = engine
        self._owner_id = owner_id

    def __call__(self, request: AnalysisExecutionInput) -> AnalysisResult:
        return self._engine.run(
            owner_id=self._owner_id,
            dataset_id=request.dataset_id,
            version_id=request.version_id,
            plan=request.plan,
        )


def build_dataset_context(
    dataset_id: uuid.UUID, dataset_name: str, version: DatasetVersionDetail
) -> DatasetContext:
    profile = version.profile
    by_name: dict[str, ColumnProfile] = (
        {c.name: c for c in profile.columns} if profile is not None else {}
    )
    columns = [_column_context(c.name, c.dtype, by_name.get(c.name)) for c in version.columns]
    return DatasetContext(
        dataset_id=dataset_id,
        dataset_name=dataset_name,
        version_id=version.id,
        version_number=version.version_number,
        row_count=version.row_count,
        column_count=version.column_count,
        columns=columns,
        profile_available=profile is not None,
        profile_sampled=profile.sampled if profile is not None else False,
        likely_id_columns=profile.likely_id_columns if profile else [],
        likely_datetime_columns=profile.likely_datetime_columns if profile else [],
        potential_target_columns=profile.potential_target_columns if profile else [],
    )


def _column_context(name: str, dtype: str, stats: ColumnProfile | None) -> ColumnContext:
    logical_type = logical_type_from_arrow(dtype).value
    if stats is None:
        return ColumnContext(name=name, dtype=dtype, logical_type=logical_type)
    minimum: float | str | None = None
    maximum: float | str | None = None
    if stats.numeric is not None:
        minimum, maximum = stats.numeric.min, stats.numeric.max
    elif stats.datetime is not None:
        minimum, maximum = stats.datetime.min, stats.datetime.max
    top = (
        [v.value[:MAX_CONTEXT_VALUE_LENGTH] for v in stats.top_values[:MAX_TOP_VALUES]]
        if stats.top_values and stats.semantic_type in ("categorical", "boolean")
        else []
    )
    return ColumnContext(
        name=name,
        dtype=dtype,
        logical_type=logical_type,
        semantic_type=stats.semantic_type,
        missing_pct=stats.missing_pct,
        unique_count=stats.unique_count,
        is_likely_id=stats.is_likely_id,
        is_potential_target=stats.is_potential_target,
        top_values=top,
        min=minimum,
        max=maximum,
    )


class ServiceMLTrainingTool:
    name = "train_ml_models"
    description = "Train, evaluate and track allowlisted models for a validated MLPlan."

    def __init__(self, service: MLService, owner_id: uuid.UUID) -> None:
        self._service = service
        self._owner_id = owner_id

    def __call__(self, request: MLTrainingInput) -> MLTrainingResult:
        return self._service.train(
            owner_id=self._owner_id,
            dataset_id=request.dataset_id,
            version_id=request.version_id,
            plan=request.plan,
            workflow_id=request.workflow_id,
        )


# --- tool catalogue (the schemas an LLM will see from Phase 6) -------------------------------


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]


AGENT_TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        ServiceDatasetContextTool.name,
        ServiceDatasetContextTool.description,
        DatasetContextInput,
        DatasetContext,
    ),
    ToolDefinition(
        EngineAnalysisExecutionTool.name,
        EngineAnalysisExecutionTool.description,
        AnalysisExecutionInput,
        AnalysisResult,
    ),
    ToolDefinition(
        ServiceMLTrainingTool.name,
        ServiceMLTrainingTool.description,
        MLTrainingInput,
        MLTrainingResult,
    ),
    ToolDefinition(
        "build_visualization_spec",
        "Choose a validated chart spec for an analysis result.",
        VisualizationInput,
        VisualizationSpec,
    ),
    ToolDefinition(
        "build_report_data",
        "Assemble the fact-only report (key metrics, provenance) for a completed analysis.",
        ReportInput,
        ReportData,
    ),
)
