"""Run a structured AnalysisPlan against one of your dataset versions.

This is the deterministic engine only (bounded by the query timeout and result limits),
exposed for testing and smoke tests. Natural-language questions go through background
jobs (``POST /datasets/{id}/jobs``), whose workflow calls the same AnalysisEngine.
"""

import uuid
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import AnalysisEngineDep, CurrentUser, QueryRateLimit
from app.schemas.errors import ErrorResponse
from app.services.analysis.plan import AnalysisPlan
from app.services.analysis.results import AnalysisResult

router = APIRouter(prefix="/datasets", tags=["analysis engine"])


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: uuid.UUID | None = Field(
        default=None, description="Dataset version to query; defaults to the latest."
    )
    plan: AnalysisPlan


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


@router.post(
    "/{dataset_id}/query",
    summary="Execute a structured AnalysisPlan (deterministic engine, no LLM)",
    description=(
        "Compiles the plan against the version's schema into parameterised SQL and runs it "
        "in a sandboxed DuckDB over the version's Parquet copy. No SQL or code is accepted: "
        "only the AnalysisPlan DSL. See docs/analytics-engine.md."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Dataset or version not found (or owned by another user)."),
        422: _error(
            "Invalid plan (VALIDATION_ERROR / INVALID_ANALYSIS_PLAN), or result/time/memory "
            "limit exceeded (RESULT_TOO_LARGE, QUERY_TIMEOUT, QUERY_RESOURCE_LIMIT)."
        ),
        429: _error("Query rate limit reached (RATE_LIMITED); see Retry-After."),
        503: _error("Every query slot stayed busy (SERVER_BUSY); see Retry-After."),
    },
    dependencies=[QueryRateLimit],
)
def run_query(
    dataset_id: uuid.UUID, body: QueryRequest, user: CurrentUser, engine: AnalysisEngineDep
) -> AnalysisResult:
    return engine.run(
        owner_id=user.id, dataset_id=dataset_id, plan=body.plan, version_id=body.version_id
    )
