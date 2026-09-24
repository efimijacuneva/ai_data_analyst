"""Upload/ingestion errors. Messages are generic: they never echo file contents."""

from http import HTTPStatus

from app.core.errors import AppError


class UnsupportedFileTypeError(AppError):
    status_code = HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    code = "UNSUPPORTED_FILE_TYPE"
    message = "Only CSV (.csv) and Excel (.xlsx) files are supported."


class FileTooLargeError(AppError):
    status_code = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    code = "FILE_TOO_LARGE"
    message = "The file exceeds the maximum upload size."


class EmptyDatasetError(AppError):
    status_code = 422
    code = "EMPTY_DATASET"
    message = "The file contains no data rows."


class MalformedDatasetError(AppError):
    status_code = 422
    code = "MALFORMED_DATASET"
    message = "The file could not be parsed."


class DatasetLimitExceededError(AppError):
    status_code = 422
    code = "DATASET_LIMIT_EXCEEDED"
    message = "The dataset exceeds the supported number of rows or columns."
