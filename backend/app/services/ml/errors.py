"""ML engine errors. Messages may name columns and counts, never data values or internals."""

from dataclasses import asdict
from http import HTTPStatus

from app.core.errors import AppError, NotFoundError
from app.services.analysis.errors import PlanIssue


class InvalidMLPlanError(AppError):
    status_code = 422
    code = "INVALID_ML_PLAN"
    message = "The ML plan is not valid for this dataset."

    def __init__(self, issues: list[PlanIssue]) -> None:
        self.issues = issues
        super().__init__(details=[asdict(issue) for issue in issues])


class MLDataError(AppError):
    """The data cannot support the plan (a documented hard rule in docs/ml-pipeline.md).

    ``code`` is one of: ML_TOO_FEW_ROWS, ML_SINGLE_CLASS, ML_TOO_MANY_CLASSES,
    ML_CLASS_TOO_SMALL, ML_CONSTANT_TARGET, ML_TARGET_LEAKAGE, ML_HIGH_CARDINALITY,
    ML_MOSTLY_MISSING_FEATURE, ML_INVALID_TARGET_VALUES.
    """

    status_code = 422
    code = "ML_DATA_INVALID"
    message = "The dataset cannot be used for this ML task."


class MLResourceLimitError(AppError):
    """``code``: ML_TOO_MANY_ROWS, ML_MATRIX_TOO_LARGE, ML_MODEL_TOO_LARGE, ML_MEMORY_LIMIT."""

    status_code = 422
    code = "ML_RESOURCE_LIMIT"
    message = "The ML task exceeds a configured resource limit."


class MLTrainingTimeoutError(AppError):
    status_code = 422
    code = "ML_TRAINING_TIMEOUT"
    message = "Model training took longer than the allowed time and was stopped."


class MLTrainingFailedError(AppError):
    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
    code = "ML_TRAINING_FAILED"
    message = "Model training failed unexpectedly."


class MLTrackingNotConfiguredError(AppError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "ML_TRACKING_NOT_CONFIGURED"
    message = "ML is unavailable: no MLflow tracking server is configured."


class MLTrackingUnavailableError(AppError):
    status_code = HTTPStatus.SERVICE_UNAVAILABLE
    code = "ML_TRACKING_UNAVAILABLE"
    message = "The MLflow tracking server is unavailable."


class ModelNotFoundError(NotFoundError):
    code = "MODEL_NOT_FOUND"
    message = "Model not found."


class ModelArtifactError(AppError):
    """The stored artifact is missing, unreadable or fails its integrity check."""

    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
    code = "MODEL_ARTIFACT_UNAVAILABLE"
    message = "The stored model could not be loaded."


class PredictionInputError(AppError):
    status_code = 422
    code = "INVALID_PREDICTION_INPUT"
    message = "The prediction input does not match the model's feature schema."

    def __init__(self, issues: list[PlanIssue]) -> None:
        self.issues = issues
        super().__init__(details=[asdict(issue) for issue in issues])
