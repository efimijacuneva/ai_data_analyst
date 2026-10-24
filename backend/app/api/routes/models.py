"""Train, inspect and use ML models (deterministic engine, no LLM).

Training takes an explicit, validated MLPlan (an ``ml`` background job produces the same
plan from a question and trains in the worker). Everything is owner-scoped: another
user's dataset or model is indistinguishable from a missing one (404). This endpoint
trains synchronously, in a separate time- and memory-limited process
(ML_TRAIN_TIMEOUT_SECONDS); it is the engine's direct interface, like /query.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import (
    MAX_LIST_OFFSET,
    CurrentUser,
    MLServiceDep,
    PredictionRateLimit,
    TrainingRateLimit,
)
from app.schemas.errors import ErrorResponse
from app.services.analysis.results import JsonScalar
from app.services.ml.plan import MLPlan
from app.services.ml.results import MLTrainingResult, ModelInfo, PredictionResult

MAX_PREDICTION_ROWS = 10_000  # structural cap; ML_MAX_PREDICTION_ROWS is the configured one

router = APIRouter(tags=["ml models"])


class TrainModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: uuid.UUID | None = Field(
        default=None, description="Dataset version to train on; defaults to the latest."
    )
    plan: MLPlan


class PredictionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[dict[str, JsonScalar]] = Field(
        min_length=1,
        max_length=MAX_PREDICTION_ROWS,
        description="One object per row: exactly the model's feature columns.",
    )


class ModelList(BaseModel):
    items: list[ModelInfo]
    total: int
    limit: int
    offset: int


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


@router.post(
    "/datasets/{dataset_id}/models",
    status_code=status.HTTP_201_CREATED,
    summary="Train and evaluate models from a structured MLPlan",
    description=(
        "Validates the plan against the version's schema, prepares the data "
        "deterministically, trains the allowlisted candidate families on a seeded "
        "train/validation/test split, selects by the plan's validation metric, evaluates "
        "the selected model once on the test split, logs everything to MLflow and stores "
        "an owner-scoped model reference. See docs/ml-pipeline.md."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Dataset or version not found (or owned by another user)."),
        422: _error(
            "Invalid plan (VALIDATION_ERROR / INVALID_ML_PLAN), unusable data (ML_SINGLE_CLASS, "
            "ML_TOO_FEW_ROWS, ML_TARGET_LEAKAGE, ...) or a resource limit (ML_TOO_MANY_ROWS, "
            "ML_MATRIX_TOO_LARGE, ML_TRAINING_TIMEOUT, ML_MEMORY_LIMIT, ML_MODEL_TOO_LARGE)."
        ),
        429: _error("Training rate limit reached (RATE_LIMITED); see Retry-After."),
        503: _error(
            "MLflow not configured or unavailable (ML_TRACKING_*), or every training slot "
            "stayed busy (SERVER_BUSY, see Retry-After)."
        ),
    },
    dependencies=[TrainingRateLimit],
)
def train_model(
    dataset_id: uuid.UUID, body: TrainModelRequest, user: CurrentUser, service: MLServiceDep
) -> MLTrainingResult:
    return service.train(
        owner_id=user.id, dataset_id=dataset_id, plan=body.plan, version_id=body.version_id
    )


@router.get(
    "/models", summary="List your trained models", responses={401: _error("Not authenticated.")}
)
def list_models(
    user: CurrentUser,
    service: MLServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=MAX_LIST_OFFSET)] = 0,
) -> ModelList:
    items, total = service.list_models(user.id, limit=limit, offset=offset)
    return ModelList(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/models/{model_id}",
    summary="A trained model: plan, feature schema, evaluation, MLflow run reference",
    responses={401: _error("Not authenticated."), 404: _error("Model not found.")},
)
def get_model(model_id: uuid.UUID, user: CurrentUser, service: MLServiceDep) -> ModelInfo:
    return service.get_model(user.id, model_id)


@router.post(
    "/models/{model_id}/predictions",
    summary="Predict with a trained model (deterministic inference)",
    description=(
        "Each row must contain exactly the model's feature columns with values of the "
        "right type (null allowed; missing values are imputed as in training). The stored "
        "artifact is verified against its recorded SHA-256 and loaded without pickle."
    ),
    responses={
        401: _error("Not authenticated."),
        404: _error("Model not found (or owned by another user)."),
        422: _error("Rows do not match the feature schema (INVALID_PREDICTION_INPUT)."),
        429: _error("Prediction rate limit reached (RATE_LIMITED); see Retry-After."),
        500: _error("The stored artifact is missing or failed its integrity check."),
        503: _error("MLflow unavailable."),
    },
    dependencies=[PredictionRateLimit],
)
def predict(
    model_id: uuid.UUID, body: PredictionRequest, user: CurrentUser, service: MLServiceDep
) -> PredictionResult:
    return service.predict(user.id, model_id, body.rows)
