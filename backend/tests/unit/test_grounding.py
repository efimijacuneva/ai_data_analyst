"""Deterministic grounding check and the fact-only narrative."""

import math
from typing import Any

import pytest

from app.agents.grounding import FactVocabulary, check_grounding, report_facts, tidy_numbers
from app.agents.narrative import fact_only_narrative, fact_only_output, format_value
from app.agents.report import ReportData
from app.services.analysis.results import AnalysisResult, ResultColumn
from app.services.analysis.types import LogicalType
from tests.agent_fakes import FakeExecutionTool, ScriptedPlanner, category_result, run_workflow


def _report(result: AnalysisResult | None = None, **kwargs: Any) -> ReportData:
    state = run_workflow(execution_tool=FakeExecutionTool(result or category_result()), **kwargs)
    assert state.report_data is not None
    return state.report_data


@pytest.fixture(scope="module")
def vocabulary() -> FactVocabulary:
    # Facts: Games 179.97, Books 52.5, Toys 20.0; 3 groups; dataset "sales" with 5 rows.
    return FactVocabulary.from_facts(report_facts(_report()))


def _kinds(text: str, vocabulary: FactVocabulary) -> list[tuple[str, str]]:
    return [(issue.kind, issue.text) for issue in check_grounding([text], vocabulary)]


@pytest.mark.parametrize(
    "text",
    [
        "Games had the highest revenue at 179.97.",
        "Revenue for Games was about 180 while Toys reached 20.",  # rounding as written
        "Books generated $52.50 in revenue.",
        "The result has 3 groups from a dataset of 5 rows.",
        "Games leads, ahead of Books and Toys.",
        "In the sales dataset, revenue was highest for Games.",
        "The top category was “Games”.",
        "Games: 179.97; Books: 52.5; Toys: 20.0.",
        "USD values are shown for Games.",  # acronyms are not checked
    ],
)
def test_statements_supported_by_the_facts_pass(text: str, vocabulary: FactVocabulary) -> None:
    assert _kinds(text, vocabulary) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # invented metric / count
        ("Games had 42 orders.", ("number", "42")),
        ("The average order was 61.2.", ("number", "61.2")),
        # incorrect number (too far from 179.97 for the precision written)
        ("Games had the highest revenue at 181.5.", ("number", "181.5")),
        ("Games reached 179.9.", ("number", "179.9")),
        # computed numbers are not facts: shares, differences
        ("Games made up 71% of revenue.", ("number", "71%")),
        ("Games earned 127.47 more than Books.", ("number", "127.47")),
        ("Revenue totalled 1.2M.", ("number", "1.2M")),
        # unsupported category (mid-sentence name / quoted value not in the result)
        ("Revenue was highest for Electronics.", ("category", "Electronics")),
        ('The "Premium" segment leads.', ("category", "Premium")),
        # dates that are not in the result
        ("Revenue peaked on 2024-03-15.", ("date", "2024-03-15")),
        # conclusions a descriptive result cannot support
        ("Games sells more because it is popular.", ("unsupported_claim", "because")),
        ("Revenue will grow next quarter.", ("unsupported_claim", "will")),
        ("Price is correlated with revenue.", ("unsupported_claim", "correlated")),
        ("You should focus on Games.", ("unsupported_claim", "should")),
        ("Toys were driven by discounts.", ("unsupported_claim", "driven by")),
    ],
)
def test_unsupported_statements_are_flagged(
    text: str, expected: tuple[str, str], vocabulary: FactVocabulary
) -> None:
    assert expected in _kinds(text, vocabulary)


def test_percentages_match_ratio_facts() -> None:
    result = AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "columns": [
                ResultColumn(name="product_category", type=LogicalType.STRING),
                ResultColumn(name="revenue", type=LogicalType.FLOAT),  # holds a ratio here
            ],
            "rows": [["Basic", 0.4215], ["Pro", 0.12]],
            "row_count": 2,
        }
    )
    vocabulary = FactVocabulary.from_facts(report_facts(_report(result)))

    assert _kinds("Basic churn was 42.2% versus 12% for Pro.", vocabulary) == []
    assert _kinds("Basic churn was 45%.", vocabulary) == [("number", "45%")]


def test_dates_and_their_parts_are_facts() -> None:
    result = AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "columns": [
                ResultColumn(name="month", type=LogicalType.TIMESTAMP),
                ResultColumn(name="revenue", type=LogicalType.FLOAT),
            ],
            "rows": [["2024-01-01T00:00:00", 10.0], ["2024-02-01T00:00:00", 12.5]],
            "row_count": 2,
        }
    )
    vocabulary = FactVocabulary.from_facts(report_facts(_report(result)))

    assert _kinds("Revenue rose from 10 in 2024-01 to 12.5 in 2024-02.", vocabulary) == []
    assert _kinds("February 2024 had 12.5.", vocabulary) == []
    assert _kinds("March 2023 had 12.5.", vocabulary) == [("number", "2023")]
    assert _kinds("On 2024-03 revenue fell.", vocabulary) == [("date", "2024-03")]


def test_issues_are_bounded(vocabulary: FactVocabulary) -> None:
    text = " ".join(f"value {n}0001." for n in range(1, 40))

    assert len(check_grounding([text], vocabulary)) == 20


# --- fact-only narrative ------------------------------------------------------------------------


def test_fact_only_narrative_is_built_from_key_metrics_and_passes_grounding() -> None:
    report = _report()

    narrative = fact_only_narrative(report)

    assert (narrative.source, narrative.grounding) == ("fact_only", "not_applicable")
    assert narrative.summary == "The analysis returned 3 rows."
    assert narrative.key_points == [
        "Groups returned: 3.",
        "Highest sum of revenue: 179.97 (product_category: Games).",
        "Lowest sum of revenue: 20.00 (product_category: Toys).",
    ]
    facts = report_facts(report)
    output = fact_only_output(facts)
    assert check_grounding(output.texts(), FactVocabulary.from_facts(facts)) == []


def test_fact_only_narrative_mentions_truncation_and_warnings() -> None:
    result = category_result().model_copy(update={"truncated": True, "row_count": 1})
    report = _report(result)
    report = report.model_copy(
        update={"warnings": ["The result was cut to the plan's limit (top-N)."]}
    )

    output = fact_only_output(report_facts(report))

    assert output.summary == (
        "The analysis returned 1 row. The result was limited to the plan's top-N rows."
    )
    assert output.caveats == ["The result was cut to the plan's limit (top-N)."]
    assert check_grounding(output.texts(), FactVocabulary.from_facts(report_facts(report))) == []


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "no value"),
        (True, "true"),
        (False, "false"),
        (1234567, "1,234,567"),
        (1234.5678, "1,234.57"),
        (0.0, "0.00"),
        (0.000123, "0.000123"),
        ("North", "North"),
    ],
)
def test_format_value(value: Any, text: str) -> None:
    assert format_value(value) == text


def test_report_facts_are_bounded_and_hold_no_identifiers() -> None:
    report = _report()

    facts = report_facts(report)

    assert set(facts) == {
        "question", "dataset", "plan", "result", "key_metrics", "visualization", "warnings",
    }  # fmt: skip
    rendered = str(facts)
    for identifier in (report.dataset.dataset_id, report.dataset.version_id):
        assert str(identifier) not in rendered
    assert "sql" not in rendered.lower().replace("results", "")
    assert len(facts["result"]["rows"]) <= 20


@pytest.mark.parametrize(
    ("value", "tidy"),
    [
        (44.11631944444444, 44.1163),  # float noise from an average
        (234820.04000000001, 234820.04),  # never fewer than two decimals
        (1234567.891, 1234567.89),
        (0.988766123, 0.988766),
        (0.000123456789, 0.000123457),
        (-3.14159265, -3.14159),
        (0.0, 0.0),
        (7, 7),  # integers, strings, booleans and None are untouched
        ("44.11631944444444", "44.11631944444444"),
        (True, True),
        (None, None),
    ],
)
def test_tidy_numbers(value: Any, tidy: Any) -> None:
    assert tidy_numbers({"rows": [[value]]}) == {"rows": [[tidy]]}


def test_tidy_numbers_keeps_non_finite_values() -> None:
    assert math.isnan(tidy_numbers(float("nan")))
    assert tidy_numbers(float("inf")) == float("inf")


def test_the_writer_sees_tidy_numbers_and_rounded_text_is_grounded() -> None:
    """Regression: an average like 44.11631944444444 was quoted in full in the narrative."""
    result = AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "rows": [["Games", 44.11631944444444], ["Books", 65.7255605381166]],
            "row_count": 2,
        }
    )
    report = _report(result)

    facts = report_facts(report)

    assert facts["result"]["rows"] == [["Games", 44.1163], ["Books", 65.7256]]
    assert "44.11631944444444" not in str(facts)
    # The stored report keeps full precision; only the writer's view is tidied.
    assert report.result is not None
    assert report.result.preview_rows[0][1] == 44.11631944444444
    vocabulary = FactVocabulary.from_facts(facts)
    assert _kinds("Games averaged 44.12 and Books 65.73.", vocabulary) == []
    assert _kinds("Games averaged 44.1 and Books about 66.", vocabulary) == []
    assert _kinds("Games averaged 44.13.", vocabulary) == [("number", "44.13")]


def test_ml_facts_are_tidied_too() -> None:
    assert tidy_numbers({"ml": {"test_metrics": {"rmse": 2.031870123456}}}) == {
        "ml": {"test_metrics": {"rmse": 2.03187}}
    }


def test_non_finite_and_boolean_facts_are_ignored() -> None:
    vocabulary = FactVocabulary.from_facts({"a": float("nan"), "b": True, "c": None, "d": 7})

    assert vocabulary.numbers == [7.0]
    assert vocabulary.words == {"a", "b", "c", "d"}


# --- ML reports -------------------------------------------------------------------------------


def test_predictive_wording_is_allowed_only_for_ml_reports(vocabulary: FactVocabulary) -> None:
    text = "The Games model predicts revenue."

    assert ("unsupported_claim", "predicts") in _kinds(text, vocabulary)
    assert check_grounding([text], vocabulary, allow_predictive=True) == []
    future = check_grounding(["Revenue will rise."], vocabulary, allow_predictive=True)
    assert [(i.kind, i.text) for i in future] == [("unsupported_claim", "will")]


def test_a_null_key_metric_is_written_as_no_value() -> None:
    """Regression: the facts omit null values, and the fact-only writer crashed on a key
    metric without one (e.g. a sum over no rows), failing the whole job."""
    result = AnalysisResult.model_validate(
        {
            **category_result().model_dump(),
            "columns": [ResultColumn(name="revenue", type=LogicalType.FLOAT)],
            "rows": [[None]],
            "row_count": 1,
        }
    )
    state = run_workflow(
        execution_tool=FakeExecutionTool(result),
        planner=ScriptedPlanner(
            {"aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}]}
        ),
    )

    assert state.status == "succeeded"
    assert state.report_data is not None
    assert state.report_data.narrative is not None
    assert state.report_data.narrative.key_points == ["Sum of revenue: no value."]
    facts = report_facts(state.report_data)
    assert "value" not in facts["key_metrics"][0]  # the omission the writer must tolerate
