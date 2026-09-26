"""Report narrative writers.

ReportData (deterministic) -> report_facts -> LLM -> NarrativeOutput (strict)
    -> grounding check -> passed: narrative (source "llm")
                        -> failed: ONE regeneration with the issues as feedback
                                   -> still failing: NarrativeGroundingError
The report_narrative node turns any writer failure into the fact-only narrative
(source "fact_only") plus a non-fatal warning; a computed answer is never lost.
"""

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
from app.agents.report import GroundingIssue, ReportData, ReportNarrative
from app.llm.base import LLMProvider, StructuredRequest
from app.llm.schema import provider_json_schema
from app.llm.structured import LLMCallRecorder, generate

REPORT_MAX_OUTPUT_TOKENS = 2048  # a few short paragraphs
MAX_NARRATIVE_ATTEMPTS = 2  # first answer + one grounded regeneration


class NarrativeGroundingError(Exception):
    code = "REPORT_GROUNDING_FAILED"
    message = "The generated report could not be verified against the analysis result."

    def __init__(self, issues: list[GroundingIssue], attempts: int) -> None:
        super().__init__(self.message)
        self.issues = issues
        self.attempts = attempts


class ReportWriter(Protocol):
    name: str

    def write(self, report: ReportData) -> ReportNarrative:
        """Return a narrative or raise NarrativeGroundingError / LLMError."""
        ...


# --- deterministic writer ------------------------------------------------------------------


class FactOnlyReportWriter:
    """No model: key metrics and warnings rendered as sentences. Always grounded."""

    name = "fact_only"

    def write(self, report: ReportData) -> ReportNarrative:
        return fact_only_narrative(report)


def fact_only_narrative(
    report: ReportData, *, rejected: list[GroundingIssue] | None = None, llm_attempts: int = 0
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
    sentence = f"{label[:1].upper()}{label[1:]}: {format_value(metric['value'])}"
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
        system = ML_REPORT_SYSTEM_PROMPT if is_ml else REPORT_SYSTEM_PROMPT
        version = ML_REPORT_PROMPT_VERSION if is_ml else REPORT_PROMPT_VERSION
        issues: list[GroundingIssue] = []
        for attempt in range(1, MAX_NARRATIVE_ATTEMPTS + 1):
            feedback = [f"{issue.kind}: {issue.text!r} - {issue.message}" for issue in issues]
            request = StructuredRequest(
                task="report",
                system=system,
                user=report_user_message(facts, feedback),
                schema_name="report_narrative",
                json_schema=narrative_schema(),
                max_output_tokens=self._max_output_tokens,
                prompt_version=version,
            )
            output = generate(
                self._provider, request, NarrativeOutput, attempt=attempt, recorder=self._recorder
            ).value
            issues = check_grounding(output.texts(), vocabulary, allow_predictive=is_ml)
            if not issues:
                return ReportNarrative(
                    summary=output.summary,
                    key_points=output.key_points,
                    caveats=output.caveats,
                    source="llm",
                    grounding="passed",
                    llm_attempts=attempt,
                )
        raise NarrativeGroundingError(issues, attempts=MAX_NARRATIVE_ATTEMPTS)
