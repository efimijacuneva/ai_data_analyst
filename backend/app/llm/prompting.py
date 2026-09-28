"""Delimiting untrusted content in prompts.

Everything that is not a trusted instruction (the user's question, dataset names,
column names, cell-derived values, validator issues, results) goes into a data block:

    <tag>
    {"...": "JSON-encoded payload"}
    </tag>

The payload is JSON-encoded (quotes and newlines escaped) and ``<``/``>``/``&`` are
written as unicode escapes, so no string, however hostile, can close the block,
open another, or appear as bare text outside it. Tags come from a fixed allowlist.
"""

import json
import re
from typing import Any

ALLOWED_TAGS = frozenset(
    {
        "user_question",
        "dataset_context",
        "previous_attempt",
        "analysis_facts",
        "grounding_feedback",
        "structure_feedback",
    }
)


def data_block(tag: str, payload: Any) -> str:
    if tag not in ALLOWED_TAGS:
        raise ValueError(f"unknown prompt block {tag!r}")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    encoded = encoded.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<{tag}>\n{encoded}\n</{tag}>"


def extract_block(text: str, tag: str) -> Any:
    """Inverse of ``data_block`` (used by the deterministic fake provider and tests)."""
    match = re.search(rf"<{re.escape(tag)}>\n(.*?)\n</{re.escape(tag)}>", text, flags=re.S)
    if match is None:
        raise KeyError(tag)
    return json.loads(match.group(1))
