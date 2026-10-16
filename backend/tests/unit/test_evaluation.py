"""The evaluation framework: the baseline passes, and the evaluator catches wrong answers,
wrong plans and ungrounded summaries in the right layer (offline, fake provider only)."""

import json
import statistics
from pathlib import Path
from typing import Any

import pytest

from app.agents.demo import demo_responder
from app.core.config import Settings
from app.llm.providers.fake import FakeLLMProvider
from evals import __main__ as cli
from evals.cases import CATEGORIES, DEFAULT_CASES, Case, CaseFile, load_cases
from evals.dataset import LocalDataset
from evals.runner import (
    CaseResult,
    Report,
    run_case,
    run_suite,
    score,
    scripted_provider,
    write_json,
)
from evals.truth import TruthFilter, TruthSpec, expected_answer, expected_pairs, load_rows
from tests.conftest import make_settings

DATASET = "student_performance.csv"


@pytest.fixture(scope="module")
def settings() -> Settings:
    return make_settings()


@pytest.fixture(scope="module")
def dataset_path(sample_data_dir: Path) -> Path:
    return sample_data_dir / DATASET


@pytest.fixture(scope="module")
def dataset(dataset_path: Path, settings: Settings) -> LocalDataset:
    return LocalDataset(dataset_path, settings)


def _case(case_id: str) -> Case:
    return next(c for c in load_cases().cases if c.id == case_id)


def _run(case: Case, dataset: LocalDataset, settings: Settings) -> CaseResult:
    state = run_case(case, dataset, settings, scripted_provider(case))
    return score(case, state, load_rows(dataset.path), "scripted")


# --- the baseline --------------------------------------------------------------------------------


def test_the_baseline_evaluation_passes(dataset_path: Path, settings: Settings) -> None:
    cases = load_cases()

    report = run_suite(cases, dataset_path, settings)

    assert report.total == len(cases.cases) >= 30
    assert report.failed == 0, report.render()
    assert report.skipped == 0
    assert {c.category for c in cases.cases} == set(CATEGORIES)  # every category is covered
    layers = {layer for r in report.results for layer, s in r.layers.items() if s == "pass"}
    assert layers == {"analytics", "plan", "narrative"}


# --- the evaluator catches regressions -----------------------------------------------------------


def test_the_evaluation_detects_the_missing_group_answer(
    dataset: LocalDataset, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the answer rule, "which group is highest?" names the missing group (16 students
    averaging 94.19): the regression found in live testing. The evaluation must catch it."""
    monkeypatch.setattr("app.agents.nodes.exclude_missing_group_keys", lambda plan: plan)

    result = _run(_case("top-extracurricular-group"), dataset, settings)

    assert not result.passed
    assert result.layers["analytics"] == "fail"
    assert result.layers["plan"] == "fail"
    assert any("None" in reason for reason in result.reasons if reason.startswith("analytics"))
    assert any("is_not_null" in reason for reason in result.reasons)


def test_a_wrong_answer_fails_the_analytics_layer(
    dataset: LocalDataset, settings: Settings
) -> None:
    case = _case("top-3-study-hours")
    assert case.expect.result is not None
    wrong = case.model_copy(
        update={
            "expect": case.expect.model_copy(
                update={"result": case.expect.result.model_copy(update={"order": "asc"})}
            )
        }
    )

    result = _run(wrong, dataset, settings)

    assert (result.layers["analytics"], result.layers["plan"]) == ("fail", "pass")


def test_a_wrong_plan_fails_the_plan_layer(dataset: LocalDataset, settings: Settings) -> None:
    case = _case("filter-sleep-over-7")
    script = json.loads(json.dumps(case.script))
    script["plan"][0]["plan"]["filters"][0]["op"] = "gte"  # the model misread "more than"
    wrong = case.model_copy(update={"script": script})

    result = _run(wrong, dataset, settings)

    assert result.layers["plan"] == "fail"
    assert result.layers["analytics"] == "fail"  # and the number differs from the truth
    assert any("('Sleep Hours', 'gt') missing" in r for r in result.reasons)


def _with_plan(case_id: str, plan: dict[str, Any]) -> Case:
    """The case, with the model answering this plan."""
    case = _case(case_id)
    script = {**case.script, "plan": [{"decision": "plan", "reason": None, "plan": plan}]}
    return case.model_copy(update={"script": script})


def _conditional_count(column: str, op: str, value: Any = None) -> dict[str, Any]:
    condition: dict[str, Any] = {"column": column, "op": op}
    if value is not None:
        condition["value"] = value
    return {"function": "count", "alias": "matching", "filters": [condition]}


@pytest.mark.parametrize(
    ("case_id", "condition"),
    [
        # Both were answered this way by the real model (Groq run): the right number.
        ("count-high-performers", ("Performance Index", "gt", 90)),
        ("count-missing-values", ("Extracurricular Activities", "is_null", None)),
    ],
)
def test_a_conditional_count_matches_a_count_over_filtered_rows(
    case_id: str, condition: tuple[str, str, Any], dataset: LocalDataset, settings: Settings
) -> None:
    plan = {"aggregations": [_conditional_count(*condition)]}

    result = _run(_with_plan(case_id, plan), dataset, settings)

    assert result.layers == {"analytics": "pass", "plan": "pass", "narrative": "pass"}


def test_a_conditional_count_with_another_rule_still_fails(
    dataset: LocalDataset, settings: Settings
) -> None:
    plan = {"aggregations": [_conditional_count("Performance Index", "gte", 90)]}

    result = _run(_with_plan("count-high-performers", plan), dataset, settings)

    assert (result.layers["plan"], result.layers["analytics"]) == ("fail", "fail")
    assert any("('Performance Index', 'gt') missing" in r for r in result.reasons)


def test_a_conditional_count_per_group_is_not_a_filter_on_the_rows(
    dataset: LocalDataset, settings: Settings
) -> None:
    """With groups, a conditional count keeps every group (with 0), unlike a filter."""
    plan = {
        "group_by": [{"column": "Extracurricular Activities"}],
        "aggregations": [_conditional_count("Performance Index", "gt", 90)],
    }

    result = _run(_with_plan("count-high-performers", plan), dataset, settings)

    assert (result.layers["plan"], result.layers["analytics"]) == ("fail", "fail")
    assert any("('Performance Index', 'gt') missing" in r for r in result.reasons)


def test_a_rejected_plan_is_not_described_in_the_score(
    dataset: LocalDataset, settings: Settings
) -> None:
    """A plan that never passed validation is the model's answer: the reasons say so, without
    quoting it (a valid plan is still described: see the tests above)."""
    unknown_column = {"aggregations": [{"function": "avg", "column": "Shoe Size", "alias": "a"}]}

    result = _run(_with_plan("avg-performance", unknown_column), dataset, settings)

    assert result.layers["plan"] == "fail"
    assert "plan: no validated plan" in result.reasons
    assert any("PLANNING_ATTEMPTS_EXHAUSTED" in r for r in result.reasons)
    assert not any("Shoe Size" in reason for reason in result.reasons)


def _correlation_case(column: str, other_column: str) -> Case:
    """The correlation case, with the model's plan correlating these two columns."""
    case = _case("correlation-coefficient")
    script = json.loads(json.dumps(case.script))
    aggregation = script["plan"][0]["plan"]["aggregations"][0]
    aggregation["column"], aggregation["other_column"] = column, other_column
    return case.model_copy(update={"script": script})


@pytest.mark.parametrize(
    ("column", "other_column"),
    [
        pytest.param("Performance Index", "Hours Studied", id="expected order"),
        # The real-model smoke run: a valid plan once failed the plan layer for this order.
        pytest.param("Hours Studied", "Performance Index", id="reversed order"),
    ],
)
def test_a_correlation_matches_its_columns_in_either_order(
    column: str, other_column: str, dataset: LocalDataset, settings: Settings
) -> None:
    result = _run(_correlation_case(column, other_column), dataset, settings)

    assert result.layers == {"analytics": "pass", "plan": "pass", "narrative": "pass"}
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    ("column", "other_column", "reason"),
    [
        pytest.param(
            "Performance Index",
            "Previous Scores",
            "plan: columns not used: ['Hours Studied']",
            id="expected column first",
        ),
        pytest.param(
            "Previous Scores",
            "Performance Index",
            "plan: columns not used: ['Hours Studied']",
            id="expected column second",
        ),
        pytest.param(
            "Hours Studied",
            "Previous Scores",
            "lack [('correlation', 'Performance Index')]",
            id="expected column absent",
        ),
    ],
)
def test_a_correlation_with_a_wrong_column_still_fails(
    column: str, other_column: str, reason: str, dataset: LocalDataset, settings: Settings
) -> None:
    result = _run(_correlation_case(column, other_column), dataset, settings)

    assert result.layers["plan"] == "fail"
    assert result.layers["analytics"] == "fail"  # a different r than the ground truth
    assert any(reason in r for r in result.reasons), result.reasons


def test_a_summary_with_an_untraceable_number_fails_the_narrative_layer(
    dataset: LocalDataset, settings: Settings
) -> None:
    case = _case("avg-performance")
    state = run_case(case, dataset, settings, scripted_provider(case))
    assert state.report_data is not None
    assert state.report_data.narrative is not None
    narrative = state.report_data.narrative.model_copy(
        update={"summary": "The average Performance Index was 12345.6."}
    )
    tampered = state.model_copy(
        update={"report_data": state.report_data.model_copy(update={"narrative": narrative})}
    )

    result = score(case, tampered, load_rows(dataset.path), "scripted")

    assert result.layers["narrative"] == "fail"
    assert any("12345.6" in r for r in result.reasons)


def test_forbidden_claims_and_missing_mentions_fail_the_narrative_layer(
    dataset: LocalDataset, settings: Settings
) -> None:
    case = _case("hours-vs-performance")
    assert case.expect.narrative is not None
    strict = case.model_copy(
        update={
            "expect": case.expect.model_copy(
                update={
                    "narrative": case.expect.narrative.model_copy(
                        update={"mentions": ["standard deviation"], "forbidden": ["hours"]}
                    )
                }
            )
        }
    )

    result = _run(strict, dataset, settings)

    assert result.layers["narrative"] == "fail"
    assert any("does not mention 'standard deviation'" in r for r in result.reasons)
    assert any("contains 'hours'" in r for r in result.reasons)


# --- ground truth --------------------------------------------------------------------------------

ROWS = [
    {"group": "a", "value": "1", "other": "x"},
    {"group": "a", "value": "", "other": "y"},
    {"group": "b", "value": "10", "other": "x"},
    {"group": "", "value": "100", "other": "x"},
]


@pytest.mark.parametrize(
    ("spec", "answer"),
    [
        pytest.param({"aggregate": "count"}, [(None, 4.0)], id="count rows"),
        pytest.param(
            {"aggregate": "count", "column": "value"}, [(None, 3.0)], id="count ignores missing"
        ),
        pytest.param({"aggregate": "avg", "column": "value"}, [(None, 37.0)], id="avg"),
        pytest.param(
            {"aggregate": "sum", "column": "value", "group_by": "group"},
            [("a", 1.0), ("b", 10.0), (None, 100.0)],
            id="breakdown keeps the missing group, last",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "value",
                "group_by": "group",
                "order": "desc",
                "limit": 1,
            },
            [("b", 10.0)],
            id="top-N excludes the missing group",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "value",
                "group_by": "group",
                "order": "desc",
                "limit": 1,
                "exclude_missing_groups": False,
            },
            [(None, 100.0)],
            id="unless asked to keep it",
        ),
        pytest.param(
            {"aggregate": "count", "filters": [{"column": "group", "op": "is_null"}]},
            [(None, 1.0)],
            id="is_null",
        ),
        pytest.param(
            {
                "aggregate": "max",
                "column": "value",
                "filters": [{"column": "value", "op": "lt", "value": 50}],
            },
            [(None, 10.0)],
            id="numeric comparison; missing never matches",
        ),
        pytest.param(
            {"aggregate": "count", "filters": [{"column": "other", "op": "in", "value": ["y"]}]},
            [(None, 1.0)],
            id="in",
        ),
    ],
)
def test_ground_truth(spec: dict[str, Any], answer: list[Any]) -> None:
    assert expected_answer(TruthSpec.model_validate(spec), ROWS) == answer


def test_ground_truth_filter_semantics_match_sql() -> None:
    ne = TruthSpec(aggregate="count", filters=[TruthFilter(column="group", op="ne", value="a")])

    assert expected_answer(ne, ROWS) == [(None, 1.0)]  # "ne" does not match a missing value


DATED = [
    {"day": "2024-03-01", "segment": "x", "amount": "10", "other": "1"},
    {"day": "2024-07-01", "segment": "y", "amount": "30", "other": "2"},
    {"day": "2025-02-01", "segment": "x", "amount": "15", "other": "3"},
    {"day": "2025-08-01", "segment": "y", "amount": "30", "other": ""},
    {"day": "2025-09-01", "segment": "", "amount": "5", "other": "5"},
]
Y24 = {"column": "day", "op": "between", "value": ["2024-01-01", "2024-12-31"]}
Y25 = {"column": "day", "op": "between", "value": ["2025-01-01", "2025-12-31"]}


@pytest.mark.parametrize(
    ("spec", "answer"),
    [
        pytest.param(
            {"aggregate": "sum", "column": "amount", "filters": [Y25]}, [(None, 50.0)], id="between"
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "measure": {
                    "kind": "percent_change",
                    "value_filters": [Y25],
                    "baseline_filters": [Y24],
                },
            },
            [(None, 25.0)],
            id="growth: (50 - 40) / 40",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "measure": {
                    "kind": "difference",
                    "value_filters": [Y25],
                    "baseline_filters": [Y24],
                },
            },
            [(None, 10.0)],
            id="difference",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "measure": {"kind": "ratio", "value_filters": [Y24]},
            },
            [(None, pytest.approx(40 / 90 * 100))],  # 2024 is 40 of all 90
            id="ratio of a part to all rows, in percent",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "group_by": "segment",
                "measure": {"kind": "share_of_total"},
            },
            [
                ("x", pytest.approx(25 / 90 * 100)),
                ("y", pytest.approx(60 / 90 * 100)),
                (None, pytest.approx(5 / 90 * 100)),
            ],
            id="shares of all groups",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "group_by": "segment",
                "measure": {"kind": "share_of_total"},
                "order": "desc",
                "limit": 1,
            },
            [("y", pytest.approx(60 / 85 * 100))],  # of x + y = 85: the missing group is out
            id="top share: missing group excluded from the total, before the limit",
        ),
        pytest.param(
            {
                "aggregate": "sum",
                "column": "amount",
                "group_by": "segment",
                "measure": {
                    "kind": "percent_change",
                    "value_filters": [Y25],
                    "baseline_filters": [Y24],
                },
            },
            [("x", 50.0), ("y", 0.0), (None, None)],
            id="growth per group; no baseline -> None",
        ),
    ],
)
def test_ground_truth_measures(spec: dict[str, Any], answer: list[Any]) -> None:
    assert expected_answer(TruthSpec.model_validate(spec), DATED) == answer


def test_ground_truth_correlation_uses_complete_pairs() -> None:
    spec = TruthSpec(aggregate="correlation", column="amount", other_column="other")
    pairs = [(10.0, 1.0), (30.0, 2.0), (15.0, 3.0), (5.0, 5.0)]

    [(key, r)] = expected_answer(spec, DATED)

    assert key is None
    assert r == pytest.approx(statistics.correlation(*zip(*pairs, strict=True)))
    assert expected_pairs(spec, DATED) == {None: 4}
    constant = TruthSpec(aggregate="correlation", column="amount", other_column="day")
    assert expected_answer(constant, [{"amount": "1", "day": "2"}]) == [(None, None)]


def test_the_evaluation_detects_a_reversed_growth(
    dataset: LocalDataset, settings: Settings
) -> None:
    case = _case("growth-from-1-to-9-hours")
    script = json.loads(json.dumps(case.script))
    measure = script["plan"][0]["plan"]["measures"][0]
    measure["value"], measure["baseline"] = measure["baseline"], measure["value"]  # misread

    result = _run(case.model_copy(update={"script": script}), dataset, settings)

    assert result.layers["analytics"] == "fail"
    assert any(r.startswith("analytics:") for r in result.reasons)
    assert result.layers["plan"] == "pass"  # a valid plan, answering the wrong question


def test_a_case_can_use_another_dataset(dataset_path: Path, settings: Settings) -> None:
    case = _case("sales-revenue-growth-2024-2025")

    report = run_suite(CaseFile(dataset=DATASET, cases=[case]), dataset_path, settings)

    assert case.dataset == "sales.csv"
    assert report.failed == 0, report.render()


# --- modes, report, case file --------------------------------------------------------------------


def test_a_configured_run_skips_injected_failure_cases(
    dataset_path: Path, settings: Settings
) -> None:
    cases = load_cases()
    provider = FakeLLMProvider(responder=demo_responder)

    report = run_suite(cases, dataset_path, settings, mode="configured", provider=provider)

    assert report.skipped == sum(c.scripted_only for c in cases.cases) > 0
    assert (report.provider, report.model) == ("fake", "fake-model")


def test_the_report_is_readable_and_machine_readable(tmp_path: Path) -> None:
    results = [
        CaseResult(id="ok-case", category="aggregation", question="q", layers={"plan": "pass"}),
        CaseResult(
            id="bad-case",
            category="filtering",
            question="q",
            layers={"plan": "fail"},
            reasons=["plan: limit 2 != 1"],
        ),
        CaseResult(id="skipped-case", category="routing", question="q", skipped=True),
    ]
    report = Report(mode="scripted", provider="fake", model="m", dataset="d.csv", results=results)

    text = report.render()
    output = tmp_path / "report.json"
    write_json(report, output)
    data = json.loads(output.read_text(encoding="utf-8"))

    assert "TOTAL 3: 1 passed, 1 failed, 1 skipped" in text
    assert "- plan: limit 2 != 1" in text
    assert (data["total"], data["passed"], data["failed"], data["skipped"]) == (3, 1, 1, 1)
    assert data["cases"][1] == {
        "id": "bad-case",
        "category": "filtering",
        "question": "q",
        "skipped": False,
        "layers": {"plan": "fail"},
        "reasons": ["plan: limit 2 != 1"],
        "passed": False,
    }


def test_duplicate_case_ids_are_rejected(tmp_path: Path) -> None:
    raw = json.loads(DEFAULT_CASES.read_text(encoding="utf-8"))
    raw["cases"].append(raw["cases"][0])
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate case ids"):
        load_cases(path)


def test_the_command_line_runs_the_baseline(
    tmp_path: Path, settings: Settings, dataset_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    output = tmp_path / "eval.json"

    status = cli.main(["--dataset", str(dataset_path), "--json", str(output)])

    assert status == 0
    assert json.loads(output.read_text(encoding="utf-8"))["failed"] == 0
