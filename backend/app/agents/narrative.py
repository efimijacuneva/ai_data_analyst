"""Report narrative writers.

ReportData (deterministic) -> report_facts -> LLM -> NarrativeOutput (strict)
    -> unusable answer (wrong structure, invalid JSON, too long)  \
    -> grounding check failed                                      > ONE regeneration with
                                                                  /  the issues as feedback
    -> passed: narrative (source "llm")
    -> still rejected after the regeneration: NarrativeRejectedError
The report_narrative node turns any writer failure into the fact-only narrative
(source "fact_only") plus a non-fatal warning naming the cause; a computed answer is
never lost. Rejected answers are recorded by path and code only (``OutputIssue``).
"""

import re
from functools import lru_cache
from typing import Any, Protocol

from app.agents.grounding import FactVocabulary, check_grounding, report_facts
from app.agents.outputs import MAX_KEY_POINTS, MAX_POINT_LENGTH, NarrativeOutput
from app.agents.prompts import (
    ML_REPORT_PROMPT_VERSION,
    ML_REPORT_SYSTEM_PROMPT,
    REPORT_PROMPT_VERSION,
    REPORT_SYSTEM_PROMPT,
    report_user_message,
)
from app.agents.report import GroundingIssue, OutputIssue, ReportData, ReportNarrative
from app.llm.base import LLMProvider, StructuredRequest
from app.llm.errors import LLMOutputError
from app.llm.schema import provider_json_schema
from app.llm.structured import LLMCallRecorder, generate

REPORT_MAX_OUTPUT_TOKENS = 2048  # a few short paragraphs
MAX_NARRATIVE_ATTEMPTS = 2  # first answer + one regeneration (grounding or structure)
MAX_OUTPUT_ISSUES = 20
GROUNDING_FAILED = "REPORT_GROUNDING_FAILED"


class NarrativeRejectedError(Exception):
    """Every attempt was rejected. ``code`` names the last attempt's cause:
    REPORT_GROUNDING_FAILED, or the LLM output code (LLM_SCHEMA_MISMATCH,
    LLM_MALFORMED_OUTPUT, LLM_OUTPUT_TOO_LONG)."""

    def __init__(
        self,
        code: str,
        *,
        grounding_issues: list[GroundingIssue],
        output_issues: list[OutputIssue],
        attempts: int,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.grounding_issues = grounding_issues
        self.output_issues = output_issues
        self.attempts = attempts


class ReportWriter(Protocol):
    name: str

    def write(self, report: ReportData) -> ReportNarrative:
        """Return a narrative or raise NarrativeRejectedError / LLMError."""
        ...


# --- deterministic writer ------------------------------------------------------------------


class FactOnlyReportWriter:
    """No model: key metrics and warnings rendered as sentences. Always grounded."""

    name = "fact_only"

    def write(self, report: ReportData) -> ReportNarrative:
        return fact_only_narrative(report)


def fact_only_narrative(
    report: ReportData,
    *,
    rejected: list[GroundingIssue] | None = None,
    rejected_output: list[OutputIssue] | None = None,
    llm_attempts: int = 0,
) -> ReportNarrative:
    output = fact_only_output(report_facts(report))
    return ReportNarrative(
        summary=output.summary,
        key_points=output.key_points,
        caveats=output.caveats,
        source="fact_only",
        grounding="not_applicable",
        llm_attempts=llm_attempts,
        rejected_issues=rejected or [],
        rejected_output_issues=rejected_output or [],
    )


def fact_only_output(facts: dict[str, Any]) -> NarrativeOutput:
    """Sentences built only from values in ``facts`` (also used by the offline demo model)."""
    if "ml" in facts:
        ml = facts["ml"]
        count = ml["candidate_count"]
        summary = (
            f"The engine compared {format_value(count)} candidate model "
            f"{'family' if count == 1 else 'families'} for {ml['task_type']} of "
            f"{ml['target_column']} on {format_value(ml['rows_used'])} rows and selected "
            f"{ml['selected_family']} by the {ml['selection_rule'].split(';')[0]}."
        )
    else:
        result = facts["result"]
        rows = result["row_count"]
        summary = f"The analysis returned {format_value(rows)} {'row' if rows == 1 else 'rows'}."
        if result["truncated"]:
            summary += " The result was limited to the plan's top-N rows."
    key_points = [_metric_sentence(m) for m in facts["key_metrics"]][:MAX_KEY_POINTS]
    caveats = [w[:MAX_POINT_LENGTH] for w in facts["warnings"] if w][:3]
    return NarrativeOutput(summary=summary, key_points=key_points, caveats=caveats)


def _metric_sentence(metric: dict[str, Any]) -> str:
    label = str(metric["label"])
    # The facts omit null values (report_facts dumps with exclude_none): a missing value is
    # a null one, e.g. an aggregate over no rows or a growth rate without a baseline.
    sentence = f"{label[:1].upper()}{label[1:]}: {format_value(metric.get('value'))}"
    group = metric.get("group")
    if group:
        sentence += " (" + ", ".join(f"{k}: {format_value(v)}" for k, v in group.items()) + ")"
    return (sentence + ".")[:MAX_POINT_LENGTH]


def format_value(value: Any) -> str:
    if value is None:
        return "no value"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}" if value == 0 or abs(value) >= 0.01 else f"{value:.6f}"
    return str(value)


# --- LLM writer --------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def narrative_schema() -> dict[str, Any]:
    return provider_json_schema(NarrativeOutput, recursion_levels=1)


class LLMReportWriter:
    name = "llm"

    def __init__(
        self, provider: LLMProvider, *, max_output_tokens: int, recorder: LLMCallRecorder | None
    ) -> None:
        self._provider = provider
        self._max_output_tokens = min(max_output_tokens, REPORT_MAX_OUTPUT_TOKENS)
        self._recorder = recorder

    def write(self, report: ReportData) -> ReportNarrative:
        facts = report_facts(report)
        vocabulary = FactVocabulary.from_facts(facts)
        is_ml = report.kind == "ml"
        # Correlation wording is a fact only when the plan computed a correlation.
        computes_correlation = report.plan is not None and any(
            a.function == "correlation" for a in report.plan.aggregations
        )
        system = ML_REPORT_SYSTEM_PROMPT if is_ml else REPORT_SYSTEM_PROMPT
        version = ML_REPORT_PROMPT_VERSION if is_ml else REPORT_PROMPT_VERSION
        issues: list[GroundingIssue] = []
        structure_feedback: list[str] = []
        rejected_output: list[OutputIssue] = []  # every unusable answer, for the record
        code = GROUNDING_FAILED
        for attempt in range(1, MAX_NARRATIVE_ATTEMPTS + 1):
            feedback = [f"{issue.kind}: {issue.text!r} - {issue.message}" for issue in issues]
            request = StructuredRequest(
                task="report",
                system=system,
                user=report_user_message(facts, feedback, structure_feedback),
                schema_name="report_narrative",
                json_schema=narrative_schema(),
                max_output_tokens=self._max_output_tokens,
                prompt_version=version,
            )
            try:
                output = generate(
                    self._provider,
                    request,
                    NarrativeOutput,
                    attempt=attempt,
                    recorder=self._recorder,
                ).value
            except LLMOutputError as exc:  # unusable answer: repairable once, like a plan
                current = output_issues(attempt, exc.issues)
                rejected_output = [*rejected_output, *current][:MAX_OUTPUT_ISSUES]
                structure_feedback = _structure_feedback(current, exc.issues)
                issues, code = [], exc.code
                continue
            structure_feedback = []
            issues = check_grounding(
                output.texts(),
                vocabulary,
                allow_predictive=is_ml,
                allow_correlation=computes_correlation,
            )
            if not issues:
                return ReportNarrative(
                    summary=output.summary,
                    key_points=output.key_points,
                    caveats=output.caveats,
                    source="llm",
                    grounding="passed",
                    llm_attempts=attempt,
                    rejected_output_issues=rejected_output,
                )
            code = GROUNDING_FAILED
        raise NarrativeRejectedError(
            code,
            grounding_issues=issues,
            output_issues=rejected_output,
            attempts=MAX_NARRATIVE_ATTEMPTS,
        )


# --- rejected answers: path and code only ---------------------------------------------------

_NARRATIVE_FIELDS = frozenset(NarrativeOutput.model_fields)
_ISSUE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def output_issues(attempt: int, issues: list[dict[str, str]]) -> list[OutputIssue]:
    """Validation issues of an unusable answer, reduced to where and which rule.

    The answer's content never enters the record: a path keeps only the expected field
    names and list positions (a key the model invented becomes ``*``), and a code that is
    not a plain validation type becomes ``other``. Messages are not recorded.
    """
    return [
        OutputIssue(
            attempt=attempt,
            path=_safe_path(issue.get("path", "")),
            code=_safe_code(issue.get("code", "")),
        )
        for issue in issues[:MAX_OUTPUT_ISSUES]
    ]


def _safe_path(path: str) -> str:
    if not path:
        return ""
    parts = [p if p in _NARRATIVE_FIELDS or p.isdigit() else "*" for p in path.split(".")]
    return ".".join(parts)[:100]


def _safe_code(code: str) -> str:
    return code if _ISSUE_CODE.fullmatch(code) else "other"


def _structure_feedback(current: list[OutputIssue], raw: list[dict[str, str]]) -> list[str]:
    """For the regeneration: the safe path and code, plus the validator's message (it never
    contains the input: see ``validation_issues``)."""
    return [
        f"{issue.path or '(answer)'}: {issue.code} - {detail.get('message', '')[:200]}"
        for issue, detail in zip(current, raw, strict=False)
    ]
