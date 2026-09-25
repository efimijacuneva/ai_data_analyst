"""Analytical engine errors. Messages name columns/fields, never filter values or data."""

from dataclasses import asdict, dataclass
from http import HTTPStatus

from app.core.errors import AppError


@dataclass(frozen=True)
class PlanIssue:
    path: str  # e.g. "filters[2].value"
    code: str  # stable machine-readable reason, e.g. "unknown_column"
    message: str


class InvalidPlanError(AppError):
    status_code = 422
    code = "INVALID_ANALYSIS_PLAN"
    message = "The analysis plan is not valid for this dataset."

    def __init__(self, issues: list[PlanIssue]) -> None:
        self.issues = issues
        super().__init__(details=[asdict(issue) for issue in issues])


class ResultTooLargeError(AppError):
    status_code = 422
    code = "RESULT_TOO_LARGE"
    message = "The result exceeds the maximum number of rows."


class QueryTimeoutError(AppError):
    status_code = 422
    code = "QUERY_TIMEOUT"
    message = "The analysis took longer than the allowed time."


class QueryResourceLimitError(AppError):
    status_code = 422
    code = "QUERY_RESOURCE_LIMIT"
    message = "The analysis needs more memory than allowed."


class QueryExecutionError(AppError):
    status_code = 422
    code = "QUERY_EXECUTION_FAILED"
    message = "The analysis could not be computed (for example, a numeric overflow)."


class DatasetDataUnavailableError(AppError):
    status_code = HTTPStatus.INTERNAL_SERVER_ERROR
    code = "DATASET_DATA_UNAVAILABLE"
    message = "The stored data for this dataset version could not be read."
