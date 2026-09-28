"""Structured error categories for telemetry, derived from the existing error codes.

Nothing new is detected here: the application's safe error mapping already turned every
failure into a stable code (LLM_TIMEOUT, INVALID_ML_PLAN, ...). Tracing groups those
codes into a small set of categories for filtering and dashboards. No exception text,
message or payload is ever used.
"""

_EXACT = {
    "LLM_TIMEOUT": "timeout",
    "ML_TRAINING_TIMEOUT": "timeout",
    "QUERY_TIMEOUT": "timeout",
    "LLM_AUTHENTICATION_FAILED": "authentication_error",
    "LLM_RATE_LIMITED": "rate_limited",
    "LLM_UNAVAILABLE": "provider_error",
    "LLM_REQUEST_FAILED": "provider_error",
    "LLM_NOT_CONFIGURED": "provider_error",
    "LLM_ERROR": "provider_error",
    "LLM_MALFORMED_OUTPUT": "malformed_output",
    "LLM_OUTPUT_TOO_LONG": "malformed_output",
    "LLM_SCHEMA_MISMATCH": "malformed_output",
    "LLM_REFUSED": "planning_failed",
    "UNSUPPORTED_REQUEST": "planning_failed",
    "INTENT_NOT_RECOGNIZED": "planning_failed",
    "PLANNING_FAILED": "planning_failed",
    "INVALID_ANALYSIS_PLAN": "validation_error",
    "INVALID_ML_PLAN": "validation_error",
    "PLAN_NOT_STRUCTURED": "validation_error",
    "PLANNING_ATTEMPTS_EXHAUSTED": "validation_error",
    "INVALID_REQUEST": "validation_error",
    "REPORT_GROUNDING_FAILED": "grounding_failed",
    "VISUALIZATION_UNAVAILABLE": "visualization_unavailable",
    "ML_TRACKING_UNAVAILABLE": "tracking_error",
    "ML_TRACKING_NOT_CONFIGURED": "tracking_error",
    "ML_UNAVAILABLE": "ml_unavailable",
    "UNEXPECTED_NODE_FAILURE": "internal_error",
    "DATASET_DATA_UNAVAILABLE": "execution_failed",
    "JOB_CANCELLED": "cancelled",
    "JOB_TIMED_OUT": "timeout",
    "JOB_TYPE_MISMATCH": "validation_error",
}
_PREFIXES = (
    ("MODEL_ARTIFACT", "artifact_error"),
    ("ML_", "ml_training_failed"),
    ("DATASET_", "not_found"),
    ("QUERY_", "execution_failed"),
    ("RESULT_", "execution_failed"),
    ("STORAGE_", "execution_failed"),
)
_BY_KIND = {
    "provider": "provider_error",
    "planning": "planning_failed",
    "validation": "validation_error",
    "execution": "execution_failed",
    "not_found": "not_found",
    "request": "validation_error",
    "report": "grounding_failed",
    "interrupted": "cancelled",
    "internal": "internal_error",
}


def error_category(code: str | None, kind: str | None = None) -> str | None:
    if code is None:
        return None
    if code in _EXACT:
        return _EXACT[code]
    for prefix, category in _PREFIXES:
        if code.startswith(prefix):
            return category
    return _BY_KIND.get(kind or "", "error")
