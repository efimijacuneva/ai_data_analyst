"""The evaluation case schema (``cases.json`` is validated against it on load).

A case states a question and what a correct system does with it, in three separate layers:

* **analytics** (``expect.result``, ``expect.checks``): the engine's answer equals the
  independently computed ground truth (truth.py);
* **plan** (``expect.status``, ``code``, ``intent``, ``plan``, ``call_errors`` ...): the
  question was routed and planned correctly, or failed with the expected stable code;
* **narrative** (``expect.narrative``): the summary's source and grounding status, every
  number in it traceable to the ground truth, required mentions, forbidden claims.

``script`` holds the offline model's answers for the baseline run (the fake provider).
A run against a real provider ignores it and skips ``scripted_only`` cases (those inject
failures a real model cannot be asked to produce: timeouts, malformed JSON, ...).
"""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evals.truth import TruthSpec

Category = Literal[
    "aggregation",
    "filtering",
    "grouping",
    "top_bottom",
    "relationship",
    "comparison",
    "missing_values",
    "unsupported",
    "invalid_plan",
    "schema_mismatch",
    "malformed_json",
    "output_too_long",
    "ungrounded_summary",
    "provider_failure",
    "routing",
    "share",
    "difference",
    "growth",
    "correlation",
]
CATEGORIES: tuple[str, ...] = Category.__args__  # type: ignore[attr-defined]
Status = Literal["succeeded", "planning_failed", "validation_failed", "execution_failed", "failed"]


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlanExpectation(_Spec):
    """Properties the validated plan must have (a real model may add harmless extras)."""

    aggregations: list[tuple[str, str | None]] | None = None  # (function, column), required
    group_by: list[str] | None = None  # exactly these, in order
    filters: list[tuple[str, str]] = []  # (column, op), each required
    limit: int | None = None
    relevant_columns: list[str] = []  # each referenced somewhere in the plan


class NarrativeExpectation(_Spec):
    source: Literal["llm", "fact_only"] | None = None
    grounding: Literal["passed", "not_applicable"] | None = None
    mentions: list[str] = []  # case-insensitive substrings the summary must contain
    forbidden: list[str] = []  # ... and must not contain (e.g. causal or correlation claims)
    numbers_from_truth: bool = True  # every number traceable to the answer or its context
    rejected_output_codes: list[str] | None = None
    rejected_issue_kinds: list[str] | None = None


class Expectation(_Spec):
    status: Status
    code: str | None = None  # the fatal error code; None for a success
    intent: Literal["analysis", "ml", "unsupported"] | None = None
    planning_attempts: int | None = None
    plan: PlanExpectation | None = None
    result: TruthSpec | None = None
    # Shape of a grouped answer, in result order: strictly monotonic, or an overall trend
    # (least-squares slope of the value over the numeric group key) for noisy relationships.
    checks: list[
        Literal[
            "monotonic_increasing", "monotonic_decreasing", "increasing_trend", "decreasing_trend"
        ]
    ] = []
    warnings_include: list[str] = []
    # Per LLM task, the error code of each call in order (None = the call succeeded).
    call_errors: dict[str, list[str | None]] = {}
    narrative: NarrativeExpectation | None = None


class Case(_Spec):
    id: str = Field(pattern=r"^[a-z0-9-]{3,60}$")
    category: Category
    question: str = Field(min_length=1, max_length=2000)
    operation: str = Field(description="The analysis type/operation the question asks for.")
    # A file in the sample data directory; default: the case file's dataset.
    dataset: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+\.csv$")
    scripted_only: bool = False
    script: dict[Literal["route", "plan", "ml_plan", "report"], list[Any]] = {}
    expect: Expectation


class CaseFile(_Spec):
    dataset: str
    cases: list[Case]


DEFAULT_CASES = Path(__file__).with_name("cases.json")


def load_cases(path: Path = DEFAULT_CASES) -> CaseFile:
    loaded = CaseFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    ids = [case.id for case in loaded.cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ValueError(f"duplicate case ids: {duplicates}")
    return loaded
