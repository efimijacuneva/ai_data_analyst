"""Paced, budgeted, resumable real-model evaluation runs and their comparison with the
offline baseline. Offline only: the fake provider and a fake clock (nothing waits)."""

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from app.agents.demo import demo_responder
from app.agents.prompts import REPORT_SYSTEM_PROMPT, ROUTER_SYSTEM_PROMPT, planner_system_prompt
from app.agents.report import GroundingIssue, ReportNarrative
from app.core.config import Settings
from app.llm.base import LLMResponse, LLMTask, LLMUsage, StructuredRequest
from app.llm.errors import (
    LLMError,
    LLMMalformedOutputError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTimeoutError,
)
from app.llm.providers.fake import FakeLLMProvider, FakeReply
from app.llm.structured import LLMCallRecord, LLMUsageRecord
from app.services.llm_usage import LLMUsageLimitError
from evals import __main__ as cli
from evals import compare
from evals.cases import DEFAULT_CASES, Case, CaseFile, load_cases
from evals.dataset import LocalDataset
from evals.diagnostics import safe_code, safe_path
from evals.pacing import (
    COOLDOWN_SECONDS,
    DayUsage,
    PacedProvider,
    Pacer,
    PacingLimits,
    UsageLedger,
    too_large,
)
from evals.runner import (
    INTERRUPTING_CODES,
    TOO_LARGE,
    CaseResult,
    case_record,
    dry_run,
    expected_calls,
    most_calls,
    run_case,
    run_paced,
    scripted_provider,
    select_cases,
)
from evals.store import CaseRecord, PlanIssue, RunStore, RunStoreError, build_manifest
from tests.conftest import make_settings

DATASET = "student_performance.csv"
START = dt.datetime(2026, 10, 8, 12, 0, tzinfo=dt.UTC).timestamp()
ROUTE = {"intent": "analysis", "reason": "Evaluation case."}


@pytest.fixture(scope="module")
def settings() -> Settings:
    return make_settings()


@pytest.fixture(scope="module")
def dataset_path(sample_data_dir: Path) -> Path:
    return sample_data_dir / DATASET


@pytest.fixture
def offline_cli(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_settings", lambda: settings)


class Clock:
    """A clock that only moves when told to (or when something sleeps)."""

    def __init__(self, now: float = START) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _pacer(clock: Clock, ledger: UsageLedger | None = None, **limits: int) -> Pacer:
    return Pacer(
        ledger or UsageLedger(None), PacingLimits(**limits), clock=clock, sleep=clock.sleep
    )


def _reply(tokens: int) -> LLMResponse:
    usage = LLMUsage(input_tokens=tokens - 100, output_tokens=100)
    return LLMResponse(text="{}", stop_reason="complete", usage=usage)


def _request(task: LLMTask = "route") -> StructuredRequest:
    return StructuredRequest(
        task=task,
        system="s",
        user="u",
        schema_name="x",
        json_schema={},
        max_output_tokens=100,
        prompt_version="v",
    )


def _provider(**script: list[FakeReply]) -> FakeLLMProvider:
    return FakeLLMProvider(script=script, responder=demo_responder)  # type: ignore[arg-type]


def _case(case_id: str) -> Case:
    return next(case for case in load_cases().cases if case.id == case_id)


def _cases(*ids: str) -> CaseFile:
    return select_cases(load_cases(), ids=list(ids))


# --- pacing ------------------------------------------------------------------------------------


def test_requests_are_spaced() -> None:
    clock = Clock()
    provider = PacedProvider(_provider(route=[_reply(500)]), _pacer(clock, requests_per_minute=20))

    provider.complete(_request())
    provider.complete(_request())

    assert clock.slept == [3.0]  # 20 per minute


def test_a_call_waits_until_the_last_minute_has_room_for_it() -> None:
    clock = Clock()
    provider = PacedProvider(_provider(plan=[_reply(6_000)], report=[_reply(2_000)]), _pacer(clock))

    provider.complete(_request("plan"))
    clock.now += 10
    provider.complete(_request("report"))  # 6,000 + an estimated 2,500 > 7,000

    assert clock.slept == [50.0]  # until the plan call is a minute old


def test_a_call_larger_than_the_minute_budget_waits_for_an_empty_window() -> None:
    clock = Clock(START + 10)
    ledger = UsageLedger(None)
    ledger.state.recent = [(START, 500), (START + 5, 500)]
    ledger.state.largest_call["plan"] = 7_500
    provider = PacedProvider(_provider(plan=[_reply(7_400)]), _pacer(clock, ledger))

    provider.complete(_request("plan"))

    assert clock.slept == [55.0]  # both earlier calls must leave the window


def test_the_daily_budget_refuses_a_call_before_it_is_made() -> None:
    clock = Clock()
    inner = _provider(route=[_reply(1_000)])
    pacer = _pacer(clock, daily_tokens=2_500, case_reserve=0)
    provider = PacedProvider(inner, pacer)
    provider.complete(_request())
    provider.complete(_request())

    with pytest.raises(LLMUsageLimitError) as info:
        provider.complete(_request())  # 500 left, a route call is estimated at 1,000

    assert info.value.code == "LLM_USAGE_LIMIT_EXCEEDED"
    assert len(inner.requests) == 2  # the refused call was never sent
    assert pacer.used_today() == DayUsage(requests=2, tokens=2_000)


def test_the_daily_budget_starts_again_at_midnight_utc() -> None:
    clock = Clock(dt.datetime(2026, 10, 8, 23, 59, 30, tzinfo=dt.UTC).timestamp())
    pacer = _pacer(clock, daily_tokens=2_000, case_reserve=1_500)
    PacedProvider(_provider(route=[_reply(1_000)]), pacer).complete(_request())
    assert not pacer.can_start_case()

    clock.now += 60

    assert pacer.can_start_case()
    assert pacer.remaining_today() == 2_000


def test_the_ledger_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    clock = Clock()
    first = _pacer(clock, UsageLedger(path))
    PacedProvider(_provider(plan=[_reply(6_500)]), first).complete(_request("plan"))
    clock.now += 20

    restarted = _pacer(clock, UsageLedger(path))
    PacedProvider(_provider(route=[_reply(900)]), restarted).complete(_request("route"))

    assert restarted.estimate("plan") == 6_500  # learned from the earlier call
    assert clock.slept == [40.0]  # the earlier process's call still fills the last minute
    assert restarted.used_today() == DayUsage(requests=2, tokens=7_400)
    assert UsageLedger(path).state.days["2026-10-08"].tokens == 7_400


def test_a_refused_call_costs_nothing_and_a_timed_out_one_costs_its_estimate() -> None:
    clock = Clock()
    pacer = _pacer(clock)
    provider = PacedProvider(_provider(route=[LLMRateLimitError(), LLMTimeoutError()]), pacer)

    for _ in range(2):
        with pytest.raises(LLMProviderError):
            provider.complete(_request())

    assert pacer.used_today() == DayUsage(requests=2, tokens=1_000)  # the route default


def test_a_failed_call_says_why_and_a_rejected_answer_counts_its_estimate() -> None:
    clock = Clock()
    lines: list[str] = []
    pacer = Pacer(UsageLedger(None), clock=clock, sleep=clock.sleep, log=lines.append)
    too_large = LLMRequestError(details={"http_status": 413, "provider_code": "request_too_large"})
    provider = PacedProvider(_provider(plan=[too_large, LLMMalformedOutputError()]), pacer)

    for _ in range(2):
        with pytest.raises(LLMError):
            provider.complete(_request("plan"))

    assert lines == [
        "  the plan call failed: LLM_REQUEST_FAILED (HTTP 413, request_too_large)",
        "  the plan call failed: LLM_MALFORMED_OUTPUT",
    ]
    # The rejected request cost nothing; the answer the service rejected was generated.
    assert pacer.used_today() == DayUsage(requests=2, tokens=7_000)  # the plan default


# A real (short) request gap: these tests measure actual waiting, not the fake clock.
REAL_GAP = PacingLimits(requests_per_minute=600, tokens_per_minute=1_000_000)  # 100 ms apart


def test_the_paced_provider_records_how_long_each_call_waited() -> None:
    provider = PacedProvider(_provider(route=[_reply(500)]), Pacer(UsageLedger(None), REAL_GAP))

    for _ in range(3):
        provider.complete(_request())

    assert len(provider.waits_ms) == 3  # one per call
    assert provider.waits_ms[0] < 50  # nothing to wait for yet
    assert min(provider.waits_ms[1:]) >= 90  # the request gap


def test_a_recorded_latency_leaves_out_the_pacing_wait(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    case = _case("avg-performance")
    store = RunStore(tmp_path / "run")

    run_paced(
        CaseFile(dataset=DATASET, cases=[case]),
        dataset_path,
        settings,
        _provider(route=[ROUTE], plan=case.script["plan"]),
        store,
        pacer=Pacer(UsageLedger(None), REAL_GAP),
    )

    record = store.completed()["avg-performance"]
    assert [call.task for call in record.calls] == ["route", "plan", "report"]
    # The plan and report calls each waited about 100 ms for the gap; the fake answers at once.
    assert all(call.latency_ms < 50 for call in record.calls), record.calls


def test_latencies_stay_as_measured_without_one_wait_per_call(
    dataset_path: Path, settings: Settings
) -> None:
    case = _case("avg-performance")
    state = run_case(case, LocalDataset(dataset_path, settings), settings, scripted_provider(case))
    result = CaseResult(id=case.id, category=case.category, question=case.question)
    measured = [call.latency_ms for call in state.llm_calls]

    unpaced = case_record(case, result, state)
    mismatched = case_record(case, result, state, pacing_waits_ms=[1.0])
    long_waits = case_record(case, result, state, pacing_waits_ms=[10_000.0] * len(measured))

    assert [c.latency_ms for c in unpaced.calls] == measured
    assert [c.latency_ms for c in mismatched.calls] == measured
    assert [c.latency_ms for c in long_waits.calls] == [0.0] * len(measured)  # never below 0


@pytest.mark.parametrize(
    "limits",
    [
        {"requests_per_minute": 0},
        {"tokens_per_minute": 0},
        {"daily_tokens": 10_000, "case_reserve": 20_000},
        {"case_reserve": -1},
    ],
)
def test_impossible_limits_are_rejected(limits: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="must be"):
        PacingLimits(**limits)


# --- calls a case makes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_id", "expected", "at_most"),
    [
        ("avg-performance", ["route", "plan", "report"], 5),
        ("forecast-unsupported", ["route"], 1),
        ("correlation-p-value-unsupported", ["route", "plan"], 3),
        ("prediction-routed-to-ml", ["route", "ml_plan"], 3),
    ],
)
def test_the_calls_a_case_needs(case_id: str, expected: list[str], at_most: int) -> None:
    case = _case(case_id)

    assert expected_calls(case) == expected
    assert len(most_calls(case)) == at_most


def test_the_call_estimate_matches_the_workflow(dataset_path: Path, settings: Settings) -> None:
    """Every case a real model runs makes exactly the expected calls when nothing is repaired
    (the scripted answers of these cases need no repair)."""
    datasets: dict[str, LocalDataset] = {}
    for case in load_cases().cases:
        if case.scripted_only:
            continue
        name = case.dataset or DATASET
        datasets.setdefault(name, LocalDataset(dataset_path.parent / name, settings))
        state = run_case(case, datasets[name], settings, scripted_provider(case))
        assert [call.task for call in state.llm_calls] == expected_calls(case), case.id


def test_interrupting_codes_cover_every_provider_failure() -> None:
    def subclasses(cls: type[LLMProviderError]) -> set[type[LLMProviderError]]:
        found = set(cls.__subclasses__())
        return found | {sub for child in found for sub in subclasses(child)}

    codes = {cls.code for cls in subclasses(LLMProviderError)}

    assert codes | {LLMUsageLimitError.code} <= INTERRUPTING_CODES
    assert not {"LLM_REFUSED", "LLM_SCHEMA_MISMATCH", "LLM_MALFORMED_OUTPUT"} & INTERRUPTING_CODES


# --- case selection --------------------------------------------------------------------------


def test_cases_are_selected_by_id_or_category_in_file_order() -> None:
    by_id = select_cases(load_cases(), ids=["count-students", "avg-performance"])
    by_category = select_cases(load_cases(), categories=["growth"])

    assert [c.id for c in by_id.cases] == ["avg-performance", "count-students"]
    assert {c.category for c in by_category.cases} == {"growth"}
    with pytest.raises(ValueError, match="unknown case ids"):
        select_cases(load_cases(), ids=["no-such-case"])
    with pytest.raises(ValueError, match="no case matches"):
        select_cases(load_cases(), categories=["no-such-category"])


# --- the run store and resuming --------------------------------------------------------------


def test_a_run_resumes_where_it_stopped(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    store = RunStore(tmp_path / "eval-runs" / "run")
    cases = _cases("avg-performance", "count-students", "max-previous-score")

    first = run_paced(cases, dataset_path, settings, _provider(), store, max_cases=2)
    resumed_provider = _provider()
    second = run_paced(cases, dataset_path, settings, resumed_provider, store)

    assert (first.ran, first.pending, first.stop_reason) == (2, ["max-previous-score"], None)
    assert (second.ran, second.pending) == (1, [])
    assert [r.task for r in resumed_provider.requests].count("route") == 1  # only the third
    assert [r.id for r in second.report.results] == [c.id for c in cases.cases]
    assert list(store.completed()) == [c.id for c in cases.cases]


def test_a_cut_off_last_line_is_ignored_and_its_case_runs_again(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    store = RunStore(tmp_path / "run")
    cases = _cases("avg-performance", "count-students")
    run_paced(cases, dataset_path, settings, _provider(), store, max_cases=1)
    with store.results_path.open("a", encoding="utf-8") as stream:
        stream.write('{"id": "count-stu')  # the process died mid-write

    assert list(store.completed()) == ["avg-performance"]
    run_paced(cases, dataset_path, settings, _provider(), store)

    lines = store.results_path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["avg-performance", "count-students"]


def test_a_damaged_record_is_reported(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    store.results_path.write_text("not a record\n", encoding="utf-8")

    with pytest.raises(RunStoreError, match="line 1"):
        store.completed()


def test_a_run_directory_belongs_to_one_model_prompt_set_and_data(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    store = RunStore(tmp_path / "run")
    manifest = build_manifest(_provider(), DEFAULT_CASES, [dataset_path], settings)
    store.open(manifest)
    store.open(build_manifest(_provider(), DEFAULT_CASES, [dataset_path], settings))  # same

    for change in ({"model": "another-model"}, {"cases_sha256": "0" * 64}):
        with pytest.raises(RunStoreError, match=next(iter(change))):
            store.open(manifest.model_copy(update=change))


def test_a_record_keeps_the_summary_and_usage_but_never_a_prompt(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    store = RunStore(tmp_path / "run")
    case = _case("avg-performance")
    provider = _provider(route=[ROUTE], plan=case.script["plan"])

    run_paced(CaseFile(dataset=DATASET, cases=[case]), dataset_path, settings, provider, store)

    text = store.results_path.read_text(encoding="utf-8")
    record = store.completed()["avg-performance"]
    assert record.narrative is not None
    assert json.dumps(record.narrative.summary, ensure_ascii=False)[1:-1] in text
    assert [call.task for call in record.calls] == ["route", "plan", "report"]
    assert record.tokens > 0
    for prompt in (ROUTER_SYSTEM_PROMPT, planner_system_prompt(), REPORT_SYSTEM_PROMPT):
        assert json.dumps(prompt, ensure_ascii=False)[1:200] not in text


# --- interruptions and the budget inside a run ------------------------------------------------


def test_a_transient_failure_runs_the_case_once_more_after_a_pause(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    case = _case("avg-performance")
    clock = Clock()
    store = RunStore(tmp_path / "run")
    provider = _provider(route=[LLMRateLimitError(), ROUTE], plan=case.script["plan"])

    outcome = run_paced(
        CaseFile(dataset=DATASET, cases=[case]),
        dataset_path,
        settings,
        provider,
        store,
        pacer=_pacer(clock),
    )

    assert (outcome.ran, outcome.stop_reason) == (1, None)
    assert COOLDOWN_SECONDS in clock.slept
    record = store.completed()["avg-performance"]
    assert record.passed, record.reasons
    assert [c.error_code for c in record.calls] == [None, None, None]  # the second run only


def test_an_answer_rejected_as_invalid_json_is_repaired_and_scored(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    """Groq's json_validate_failed (mapped to LLM_MALFORMED_OUTPUT by the provider) is the
    model's answer: the planner tries again and the case is scored, the run goes on."""
    case = _case("avg-performance")
    rejected = LLMMalformedOutputError(
        issues=[{"path": "", "code": "malformed_json", "message": "The answer was not valid JSON."}]
    )
    store = RunStore(tmp_path / "run")

    outcome = run_paced(
        CaseFile(dataset=DATASET, cases=[case]),
        dataset_path,
        settings,
        _provider(route=[ROUTE], plan=[rejected, *case.script["plan"]]),
        store,
        pacer=_pacer(Clock()),
    )

    assert (outcome.ran, outcome.stop_reason) == (1, None)
    record = store.completed()["avg-performance"]
    assert record.passed, record.reasons
    assert record.planning_attempts == 2
    assert [(c.task, c.error_code) for c in record.calls] == [
        ("route", None),
        ("plan", "LLM_MALFORMED_OUTPUT"),
        ("plan", None),
        ("report", None),
    ]
    assert record.plan_issues == [
        PlanIssue(attempt=1, stage="answer", path="plan", code="malformed_json")
    ]


# --- diagnostics in the records -----------------------------------------------------------------


def test_a_record_keeps_the_plan_that_ran_and_its_sql_without_values(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    case = _case("count-high-performers")
    store = RunStore(tmp_path / "run")

    run_paced(
        CaseFile(dataset=DATASET, cases=[case]),
        dataset_path,
        settings,
        _provider(route=[ROUTE], plan=case.script["plan"]),
        store,
    )

    record = store.completed()["count-high-performers"]
    assert record.plan is not None
    assert record.plan["filters"] == [{"column": "Performance Index", "op": "gt", "value": 90}]
    [aggregation] = record.plan["aggregations"]
    assert (aggregation["function"], aggregation["alias"]) == ("count", "students")
    assert record.sql is not None
    assert '"Performance Index" > $p' in record.sql  # the value is a bound parameter
    assert "90" not in record.sql
    assert (record.ml_plan, record.plan_issues) == (None, [])


def test_rejected_planning_attempts_keep_only_field_paths_and_rule_codes(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    invented = {
        "decision": "plan",
        "reason": None,
        "plan": {
            "aggregations": [
                {
                    "function": "avg",
                    "column": "Performance Index",
                    "alias": "average",
                    "secret_sql": "DROP TABLE users",
                }
            ]
        },
    }
    unknown_column = {
        "decision": "plan",
        "reason": None,
        "plan": {"aggregations": [{"function": "avg", "column": "Shoe Size", "alias": "average"}]},
    }
    store = RunStore(tmp_path / "run")

    run_paced(
        _cases("avg-performance"),
        dataset_path,
        settings,
        _provider(route=[ROUTE], plan=[invented, unknown_column]),
        store,
    )

    record = store.completed()["avg-performance"]
    assert record.code == "PLANNING_ATTEMPTS_EXHAUSTED"
    assert [(i.attempt, i.stage, i.path, i.code) for i in record.plan_issues] == [
        (1, "answer", "plan.aggregations.0.*", "extra_forbidden"),  # the invented key: *
        (2, "validation", "aggregations.0.column", "unknown_column"),
    ]
    assert (record.plan, record.sql) == (None, None)  # a rejected plan is not recorded
    assert "plan: no validated plan" in record.reasons  # nor described by the score
    text = store.results_path.read_text(encoding="utf-8")
    for answer_text in ("secret_sql", "DROP TABLE", "Shoe Size"):
        assert answer_text not in text  # no rejected answer anywhere in the record


def test_an_ml_case_keeps_its_validated_ml_plan(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    case = _case("prediction-routed-to-ml")
    store = RunStore(tmp_path / "run")

    run_paced(
        CaseFile(dataset=DATASET, cases=[case]),
        dataset_path,
        settings,
        scripted_provider(case),
        store,
    )

    record = store.completed()["prediction-routed-to-ml"]
    assert record.ml_plan is not None
    assert record.ml_plan["target_column"] == "Performance Index"
    assert (record.plan, record.sql, record.plan_issues) == (None, None, [])


@pytest.mark.parametrize(
    ("path", "safe"),
    [
        ("plan.aggregations.0.secret_key", "plan.aggregations.0.*"),
        ("aggregations[1].filters[0].op", "aggregations.1.filters.0.op"),
        ("plan", "plan"),
        ("", ""),
    ],
)
def test_a_path_keeps_schema_names_and_positions_only(path: str, safe: str) -> None:
    assert safe_path(path) == safe


@pytest.mark.parametrize(
    ("code", "safe"), [("extra_forbidden", "extra_forbidden"), ("Bad code!", "other")]
)
def test_a_rule_code_is_kept_only_if_it_is_an_identifier(code: str, safe: str) -> None:
    assert safe_code(code) == safe


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            LLMRequestError(details={"http_status": 413, "provider_code": "rate_limit_exceeded"}),
            True,
        ),
        (LLMRequestError(details={"http_status": 400, "provider_code": "model_not_found"}), False),
        (LLMRequestError(), False),
        (LLMRateLimitError(), False),
    ],
)
def test_only_an_http_413_is_too_large_for_the_tier(error: LLMError, expected: bool) -> None:
    assert too_large(error) is expected


def test_a_request_too_large_for_the_tier_is_stored_unscored_and_the_run_goes_on(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    """Groq's free tier refused a second plan as larger than its per-minute limit (HTTP 413):
    waiting cannot help, so the case is stored as not scored and the next one runs."""
    too_big = LLMRequestError(details={"http_status": 413, "provider_code": "rate_limit_exceeded"})
    cases = _cases("avg-performance", "count-students")
    provider = _provider(route=[ROUTE], plan=[too_big, *_case("count-students").script["plan"]])
    store = RunStore(tmp_path / "run")

    outcome = run_paced(cases, dataset_path, settings, provider, store, pacer=_pacer(Clock()))

    assert (outcome.ran, outcome.stop_reason, outcome.pending) == (2, None, [])
    assert outcome.not_scored == ["avg-performance"]
    stored = store.completed()
    unscored = stored["avg-performance"]
    assert (unscored.outcome, unscored.passed, unscored.layers) == ("too_large", False, {})
    assert unscored.reasons == [TOO_LARGE]
    assert (stored["count-students"].outcome, stored["count-students"].passed) == ("scored", True)
    [row] = [r for r in outcome.report.results if r.id == "avg-performance"]
    assert (row.skipped, row.reasons) == (True, [TOO_LARGE])
    assert outcome.report.failed == 0  # a limit of the tier is not a failure of the model

    resumed = _provider()
    again = run_paced(cases, dataset_path, settings, resumed, store, pacer=_pacer(Clock()))

    assert (again.ran, again.not_scored, resumed.requests) == (0, ["avg-performance"], [])


def test_records_written_by_earlier_versions_still_load(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    line = _record("avg-performance").model_dump(mode="json")
    for added_later in ("outcome", "plan", "ml_plan", "sql", "plan_issues"):
        del line[added_later]
    store.results_path.write_text(json.dumps(line) + "\n", encoding="utf-8")

    record = store.completed()["avg-performance"]

    assert record.outcome == "scored"
    assert (record.plan, record.ml_plan, record.sql, record.plan_issues) == (None, None, None, [])


def test_a_case_interrupted_for_good_is_not_scored_and_the_run_stops(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    clock = Clock()
    store = RunStore(tmp_path / "run")
    provider = _provider(route=[LLMRateLimitError()])

    outcome = run_paced(
        _cases("avg-performance", "count-students"),
        dataset_path,
        settings,
        provider,
        store,
        pacer=_pacer(clock),
    )

    assert outcome.ran == 0
    assert outcome.stop_reason is not None
    assert "LLM_RATE_LIMITED" in outcome.stop_reason
    assert outcome.pending == ["avg-performance", "count-students"]
    assert store.completed() == {}
    assert len(provider.requests) == 2  # one retry, and the second case never started
    assert clock.slept.count(COOLDOWN_SECONDS) == 1


def test_the_budget_stops_a_case_part_way_without_scoring_it(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    ledger = UsageLedger(None)
    ledger.state.largest_call["plan"] = 200_000  # more than a day's budget
    provider = _provider(route=[ROUTE])
    store = RunStore(tmp_path / "run")

    outcome = run_paced(
        _cases("avg-performance"),
        dataset_path,
        settings,
        provider,
        store,
        pacer=_pacer(Clock(), ledger),
    )

    assert outcome.stop_reason is not None
    assert "LLM_USAGE_LIMIT_EXCEEDED" in outcome.stop_reason
    assert [r.task for r in provider.requests] == ["route"]  # the plan call was never sent
    assert store.completed() == {}


def test_a_case_starts_only_if_its_worst_case_fits_today(
    tmp_path: Path, dataset_path: Path, settings: Settings
) -> None:
    ledger = UsageLedger(None)
    ledger.state.days["2026-10-08"] = DayUsage(requests=40, tokens=135_000)
    provider = _provider()

    outcome = run_paced(
        _cases("avg-performance"),
        dataset_path,
        settings,
        provider,
        RunStore(tmp_path / "run"),
        pacer=_pacer(Clock(), ledger),
    )

    assert outcome.stop_reason is not None
    assert outcome.stop_reason.startswith("daily token budget: 15,000 tokens left")
    assert provider.requests == []


def test_a_dry_run_calls_nothing_and_writes_nothing(tmp_path: Path) -> None:
    ledger = UsageLedger(None)
    ledger.state.days["2026-10-08"] = DayUsage(requests=10, tokens=120_000)
    store = RunStore(tmp_path / "run")

    text = dry_run(
        _cases("avg-performance", "forecast-unsupported", "prompt-injection"),
        store,
        pacer=_pacer(Clock(), ledger),
    )

    assert "5 calls, about 12,500 tokens (at most 7 calls, 22,000 tokens)" in text
    assert "left 30,000" in text
    # 30,000 left: the first case fits; then 19,500 is below the 20,000 a case may need.
    assert "About 1 of the 3 case(s) fit in today's budget." in text
    assert not store.directory.exists()


# --- the command line -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--max-cases", "1"], "--max-cases applies to --mode configured only"),
        (["--case-reserve", "0"], "--case-reserve applies to --mode configured only"),
        (["--mode", "configured"], "--mode configured needs --run-dir"),
        (["--only", "no-such-case"], "unknown case ids"),
        (
            ["--mode", "configured", "--run-dir", "x", "--daily-token-budget", "10"],
            "the case reserve must be between",
        ),
    ],
)
def test_command_line_usage_errors(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str], offline_cli: None
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 2
    assert message in capsys.readouterr().err


def test_the_command_line_runs_resumes_and_finishes_a_configured_run(
    tmp_path: Path, dataset_path: Path, capsys: pytest.CaptureFixture[str], offline_cli: None
) -> None:
    run_dir = tmp_path / "eval-runs" / "smoke"
    argv = ["--mode", "configured", "--run-dir", str(run_dir), "--dataset", str(dataset_path)]
    argv += ["--only", "forecast-unsupported,prompt-injection"]

    assert cli.main([*argv, "--dry-run"]) == 0
    assert "Dry run" in capsys.readouterr().out
    assert not run_dir.exists()
    assert cli.main([*argv, "--max-cases", "1"]) == cli.EXIT_UNFINISHED
    assert "1 case(s) still to run" in capsys.readouterr().out
    assert cli.main(argv) in (0, 1)
    assert list(RunStore(run_dir).completed()) == ["forecast-unsupported", "prompt-injection"]

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["model"] = "another-model"
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert cli.main(argv) == cli.EXIT_OTHER_RUN
    assert "belongs to a different run" in capsys.readouterr().err


# --- comparison with the offline baseline ------------------------------------------------------


def _call(task: LLMTask, tokens: int) -> LLMCallRecord:
    return LLMCallRecord(
        task=task,
        provider="openai_compatible",
        model="real-model",
        prompt_version="v",
        attempt=1,
        status="ok",
        latency_ms=200.0,
        usage=LLMUsageRecord(input=tokens - 50, output=50, total=tokens),
    )


def _record(case_id: str, **changes: Any) -> CaseRecord:
    case = _case(case_id)
    values: dict[str, Any] = {
        "id": case.id,
        "category": case.category,
        "question": case.question,
        "passed": True,
        "layers": {"analytics": "pass", "plan": "pass", "narrative": "pass"},
        "reasons": [],
        "status": "succeeded",
        "code": None,
        "intent": "analysis",
        "planning_attempts": 1,
        "narrative": ReportNarrative(
            summary="s", key_points=[], caveats=[], source="llm", grounding="passed", llm_attempts=1
        ),
        "calls": [_call("route", 900), _call("plan", 6_000), _call("report", 2_100)],
        "finished_at": "2026-10-08T12:00:00+00:00",
    }
    return CaseRecord(**{**values, **changes})


def test_the_comparison_reports_both_runs_by_category(
    tmp_path: Path,
    dataset_path: Path,
    settings: Settings,
    capsys: pytest.CaptureFixture[str],
    offline_cli: None,
) -> None:
    run_dir = tmp_path / "eval-runs" / "groq"
    store = RunStore(run_dir)
    store.open(build_manifest(_provider(), DEFAULT_CASES, [dataset_path], settings))
    fact_only = ReportNarrative(
        summary="facts",
        key_points=[],
        caveats=[],
        source="fact_only",
        grounding="not_applicable",
        llm_attempts=2,
        rejected_issues=[GroundingIssue(kind="number", text="12.5", message="not in the facts")],
    )
    records = [
        _record("avg-performance"),
        _record(
            "count-students",
            passed=False,
            layers={"analytics": "pass", "plan": "pass", "narrative": "fail"},
            reasons=["narrative: source fact_only != llm"],
            planning_attempts=2,
            narrative=fact_only,
        ),
        _record(
            "forecast-unsupported",
            layers={"analytics": "n/a", "plan": "pass", "narrative": "n/a"},
            status="planning_failed",
            code="UNSUPPORTED_REQUEST",
            intent="unsupported",
            planning_attempts=0,
            narrative=None,
            calls=[_call("route", 800)],
        ),
    ]
    for record in records:
        store.append(record)

    assert compare.main([str(run_dir), "--dataset", str(dataset_path)]) == 0

    data = json.loads((run_dir / compare.JSON_FILE).read_text(encoding="utf-8"))
    markdown = (run_dir / compare.MARKDOWN_FILE).read_text(encoding="utf-8")
    assert capsys.readouterr().out == markdown
    assert data["overall"]["cases"] == 3
    assert (data["overall"]["offline_passed"], data["overall"]["real_passed"]) == (3, 2)
    assert data["overall"]["real_layers"]["narrative"] == [1, 2]
    aggregation = next(row for row in data["categories"] if row["category"] == "aggregation")
    assert (aggregation["offline_passed"], aggregation["real_passed"]) == (2, 1)
    assert data["regressions"] == [
        {
            "id": "count-students",
            "category": "aggregation",
            "reasons": ["narrative: source fact_only != llm"],
        }
    ]
    usage = {row["task"]: row for row in data["usage"]["by_task"]}
    assert (usage["route"]["calls"], usage["route"]["tokens"]) == (3, 2_600)
    assert data["usage"]["total_tokens"] == 2_600 + 2 * 6_000 + 2 * 2_100
    assert data["planning"] == {"cases_planned": 2, "repaired": 1}
    assert data["narratives"]["fact_only_causes"] == {"grounding: number": 1}
    assert data["offline_only"]["cases"] == sum(c.scripted_only for c in load_cases().cases)
    assert "count-students" not in data["not_run"]
    assert "| aggregation | 2 | 2/2 | 1/2 | 2/2 | 2/2 | 1/2 |" in markdown
    assert "- `count-students` (aggregation)" in markdown
    assert "fact-only 1. Why fact-only: grounding: number (1)." in markdown


def test_the_comparison_lists_cases_too_large_for_the_tier_apart(
    tmp_path: Path, dataset_path: Path, settings: Settings, offline_cli: None
) -> None:
    run_dir = tmp_path / "eval-runs" / "groq"
    store = RunStore(run_dir)
    store.open(build_manifest(_provider(), DEFAULT_CASES, [dataset_path], settings))
    store.append(_record("avg-performance"))
    store.append(
        _record(
            "count-students",
            outcome="too_large",
            passed=False,
            layers={},
            reasons=[TOO_LARGE],
            status="failed",
            code="LLM_REQUEST_FAILED",
            narrative=None,
            calls=[_call("route", 900)],
        )
    )

    data = compare.compare(run_dir, DEFAULT_CASES, dataset_path)

    assert (data["overall"]["cases"], data["overall"]["real_passed"]) == (1, 1)
    assert data["too_large"] == ["count-students"]
    assert "count-students" not in data["not_run"]
    assert data["usage"]["calls"] == 4  # what the unscored case spent still counts
    assert "(HTTP 413): count-students." in compare.render_markdown(data)


def test_the_comparison_needs_a_run_with_finished_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], offline_cli: None
) -> None:
    with pytest.raises(SystemExit):
        compare.main([str(tmp_path)])

    assert "not a run directory" in capsys.readouterr().err
