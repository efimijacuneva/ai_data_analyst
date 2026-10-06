"""The evaluation framework: the baseline passes, and the evaluator catches wrong answers,
wrong plans and ungrounded summaries in the right layer (offline, fake provider only)."""

import json
from pathlib import Path
from typing import Any

import pytest

from app.agents.demo import demo_responder
from app.core.config import Settings
from app.llm.providers.fake import FakeLLMProvider
from evals import __main__ as cli
from evals.cases import CATEGORIES, DEFAULT_CASES, Case, load_cases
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
from evals.truth import TruthFilter, TruthSpec, expected_answer, load_rows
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
