"""What may leave the application as telemetry: an explicit allowlist.

Every metadata dictionary sent to a tracing backend passes ``safe_metadata``:

* only **allowlisted keys** (identifiers, codes, counts, timings, versions) survive;
* values must be scalars; strings must be short (<= 200 characters) and match a
  conservative character set (letters, digits and ``_ . : , / @ + = -`` and space), so a
  prompt, a JSON document, a traceback, a dataset row or a header cannot fit;
* anything else is dropped (never truncated into a partial secret).

There is deliberately **no** option to record questions, prompts, completions, dataset
rows or predictions: the tracing layer never receives them. ``mask_payload`` is a second
line of defence installed in the SDK: whatever would be exported as observation
input/output is replaced, and metadata is filtered again.
"""

import math
import re
from collections.abc import Mapping
from typing import Any

from app.observability.base import SafeValue

MAX_VALUE_LENGTH = 200
REDACTED = "[redacted]"
_SAFE_TEXT = re.compile(r"^[A-Za-z0-9 _.:,/@+=-]*$")

ALLOWED_KEYS = frozenset(
    {
        # correlation (internal identifiers only)
        "workflow_id", "dataset_id", "dataset_version_id", "requested_version_id",
        "request_id", "job_id", "model_id", "mlflow_run_id", "mlflow_experiment_id",
        # workflow
        "status", "route", "intent", "planner", "planning_attempts", "failed_node",
        "error_code", "error_category", "duration_ms", "node_count", "warning_count",
        "llm_call_count", "llm_tokens_total", "app_version",
        # nodes
        "node", "attempt", "retry_kind", "outcome", "valid", "issue_count", "issue_codes",
        "row_count", "column_count", "version_number", "profile_available", "truncated",
        "mode", "task_type", "selected_family", "candidate_count", "rows_used",
        "chart_type", "chart_count", "report_kind", "key_metric_count",
        # narrative / grounding
        "narrative_source", "grounding", "llm_attempts", "rejected_issue_count",
        "rejected_issue_kinds",
        # LLM calls (the LLMCallRecord fields)
        "task", "provider", "model", "prompt_version", "latency_ms", "max_output_tokens",
    }
)  # fmt: skip


def safe_value(value: Any) -> tuple[bool, SafeValue]:
    if value is None or isinstance(value, bool | int):
        return True, value
    if isinstance(value, float):
        return (True, value) if math.isfinite(value) else (False, None)
    if isinstance(value, str) and len(value) <= MAX_VALUE_LENGTH and _SAFE_TEXT.fullmatch(value):
        return True, value
    return False, None


def safe_metadata(metadata: Mapping[str, Any] | None) -> dict[str, SafeValue]:
    clean: dict[str, SafeValue] = {}
    for key, value in (metadata or {}).items():
        if key not in ALLOWED_KEYS:
            continue
        ok, safe = safe_value(value)
        if ok:
            clean[key] = safe
    return clean


def mask_payload(*, data: Any, **_: Any) -> Any:
    """SDK-level mask for observation input/output/metadata (defence in depth)."""
    if data is None:
        return None
    if isinstance(data, Mapping):
        return safe_metadata(data)
    return REDACTED
