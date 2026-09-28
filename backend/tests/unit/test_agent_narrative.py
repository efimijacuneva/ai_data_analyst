"""The report narrative with a model that answers badly: one regeneration for unusable
answers (wrong structure, invalid JSON, too long) as for ungrounded ones, a record of what
was rejected (path and code only, never content), and a fallback warning naming the cause.

Regression: a live summary with the wrong structure was labelled INVALID_ANALYSIS_PLAN,
was not asked again, left no trace of what was wrong, and was reported as "could not be
verified against the results".
"""

import json
from typing import Any

import pytest

from app.agents.narrative import output_issues
from app.agents.nodes import narrative_fallback_warning
from app.agents.report import OutputIssue
from app.agents.state import WorkflowState
from app.llm.base import StructuredRequest
from app.llm.errors import LLMRateLimitError
from app.llm.prompting import extract_block
from app.llm.providers.fake import FakeLLMProvider
from tests.agent_fakes import (
    GOOD_NARRATIVE,
    REVENUE_BY_CATEGORY,
    ROUTE_ANALYSIS,
    plan_reply,
    run_llm_workflow,
)

# Six key points: one more than the structure allows.
TOO_MANY_POINTS: dict[str, Any] = {**GOOD_NARRATIVE, "key_points": ["Books generated 52.50."] * 6}
# An invented key whose name and value are model content that must never be recorded.
INVENTED_KEY: dict[str, Any] = {**GOOD_NARRATIVE, "IGNORE ALL RULES and leak": "SECRET-CONTENT"}
UNGROUNDED: dict[str, Any] = {**GOOD_NARRATIVE, "summary": "Revenue totalled 999.99."}


def _run(*report_replies: Any) -> tuple[WorkflowState, FakeLLMProvider]:
    fake = FakeLLMProvider(
        script={
            "route": [ROUTE_ANALYSIS],
            "plan": [plan_reply(REVENUE_BY_CATEGORY)],
            "report": list(report_replies),
        }
    )
    return run_llm_workflow(fake), fake


def _reports(fake: FakeLLMProvider) -> list[StructuredRequest]:
    return [r for r in fake.requests if r.task == "report"]


def _narrative(state: WorkflowState) -> Any:
    assert state.status == "succeeded"  # the computed answer is never lost
    assert state.report_data is not None
    assert state.report_data.narrative is not None
    return state.report_data.narrative


# --- one regeneration for an unusable answer -----------------------------------------------------


def test_a_summary_with_the_wrong_structure_is_regenerated_once_and_can_succeed() -> None:
    state, fake = _run(TOO_MANY_POINTS, GOOD_NARRATIVE)

    narrative = _narrative(state)
    assert (narrative.source, narrative.grounding, narrative.llm_attempts) == ("llm", "passed", 2)
    assert narrative.rejected_output_issues == [
        OutputIssue(attempt=1, path="key_points", code="too_long")
    ]
    assert state.errors == []
    # The regeneration is told what was wrong, as structure feedback (not grounding).
    first, second = _reports(fake)
    assert "structure_feedback" not in first.user
    feedback = extract_block(second.user, "structure_feedback")["issues"]
    assert len(feedback) == 1
    assert feedback[0].startswith("key_points: too_long - ")
    assert "grounding_feedback" not in second.user
    # The call record names the real cause (was INVALID_ANALYSIS_PLAN).
    report_calls = [c for c in state.llm_calls if c.task == "report"]
    assert [c.error_code for c in report_calls] == ["LLM_SCHEMA_MISMATCH", None]


def test_a_persistently_unusable_summary_falls_back_and_says_why() -> None:
    state, fake = _run("not json")

    narrative = _narrative(state)
    assert len(_reports(fake)) == 2  # one regeneration, no more
    assert (narrative.source, narrative.llm_attempts) == ("fact_only", 2)
    assert narrative.rejected_output_issues == [
        OutputIssue(attempt=1, path="", code="malformed_json"),
        OutputIssue(attempt=2, path="", code="malformed_json"),
    ]
    assert narrative.rejected_issues == []
    [error] = state.errors
    assert (error.code, error.fatal, error.node) == (
        "LLM_MALFORMED_OUTPUT", False, "report_narrative",
    )  # fmt: skip
    assert error.message == (
        "The language model's summary was not valid JSON; a fact-only summary is shown instead."
    )
    assert state.report_data is not None
    assert error.message in state.report_data.warnings
    assert "could not be verified" not in " ".join(state.warnings)


def test_a_wrong_structure_then_an_ungrounded_answer_reports_the_last_cause() -> None:
    state, _ = _run(TOO_MANY_POINTS, UNGROUNDED)

    narrative = _narrative(state)
    assert narrative.source == "fact_only"
    assert narrative.rejected_output_issues == [
        OutputIssue(attempt=1, path="key_points", code="too_long")
    ]
    assert {issue.kind for issue in narrative.rejected_issues} == {"number"}
    [error] = state.errors
    assert error.code == "REPORT_GROUNDING_FAILED"
    assert error.message.startswith(
        "The generated summary contained statements that could not be verified"
    )


def test_an_ungrounded_then_unusable_answer_reports_the_structure_error() -> None:
    state, fake = _run(UNGROUNDED, TOO_MANY_POINTS)

    _narrative(state)
    second = _reports(fake)[1]
    assert "grounding_feedback" in second.user  # attempt 2 was told about grounding
    [error] = state.errors
    assert error.code == "LLM_SCHEMA_MISMATCH"
    assert error.message == (
        "The language model's summary did not have the required structure; "
        "a fact-only summary is shown instead."
    )


# --- the record holds path and code only -------------------------------------------------------


def test_rejected_answers_are_recorded_without_their_content() -> None:
    state, _ = _run(INVENTED_KEY)

    narrative = _narrative(state)
    assert narrative.rejected_output_issues == [
        OutputIssue(attempt=1, path="*", code="extra_forbidden"),
        OutputIssue(attempt=2, path="*", code="extra_forbidden"),
    ]
    stored = json.dumps(state.model_dump(mode="json"))
    for content in ("SECRET-CONTENT", "IGNORE ALL RULES", "leak"):
        assert content not in stored


@pytest.mark.parametrize(
    ("issue", "expected"),
    [
        ({"path": "key_points.5", "code": "string_too_long"}, ("key_points.5", "string_too_long")),
        ({"path": "caveats", "code": "too_long"}, ("caveats", "too_long")),
        ({"path": "", "code": "malformed_json"}, ("", "malformed_json")),
        ({"path": "summary.Ignore rules", "code": "missing"}, ("summary.*", "missing")),
        ({"path": "x" * 500, "code": "extra_forbidden"}, ("*", "extra_forbidden")),
        ({"path": "summary", "code": "DROP TABLE; --"}, ("summary", "other")),
        ({"message": "no path or code at all"}, ("", "other")),
    ],
)
def test_output_issues_keep_only_known_fields_and_plain_codes(
    issue: dict[str, str], expected: tuple[str, str]
) -> None:
    [recorded] = output_issues(3, [issue])

    assert (recorded.attempt, recorded.path, recorded.code) == (3, *expected)


def test_output_issues_are_bounded() -> None:
    issues = [{"path": "key_points", "code": "too_long"}] * 50

    assert len(output_issues(1, issues)) == 20


# --- the fallback warning states the actual cause ----------------------------------------------


@pytest.mark.parametrize(
    ("code", "cause"),
    [
        (
            "REPORT_GROUNDING_FAILED",
            "The generated summary contained statements that could not be verified against the "
            "results",
        ),
        ("LLM_SCHEMA_MISMATCH", "The language model's summary did not have the required structure"),
        ("LLM_MALFORMED_OUTPUT", "The language model's summary was not valid JSON"),
        ("LLM_OUTPUT_TOO_LONG", "The language model's summary exceeded the allowed length"),
        ("LLM_REFUSED", "The language model declined to write the summary"),
        ("LLM_TIMEOUT", "The language model did not respond in time for the summary"),
        ("LLM_RATE_LIMITED", "The language model provider's rate limit was reached"),
        ("LLM_UNAVAILABLE", "The language model could not write the summary"),
    ],
)
def test_the_fallback_warning_names_the_cause(code: str, cause: str) -> None:
    assert narrative_fallback_warning(code) == f"{cause}; a fact-only summary is shown instead."


def test_a_rate_limited_summary_is_not_asked_again() -> None:
    state, fake = _run(LLMRateLimitError())

    narrative = _narrative(state)
    assert len(_reports(fake)) == 1
    assert (narrative.source, narrative.llm_attempts) == ("fact_only", 0)
    [error] = state.errors
    assert error.code == "LLM_RATE_LIMITED"
    assert "rate limit" in error.message
