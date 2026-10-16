"""Run the evaluation cases through the real workflow and score them in three layers.

Each case runs the production LangGraph workflow (router, planner, validator with the answer
rules, engine, visualization, report, grounded narrative) against ``LocalDataset``. Only the
language model is chosen by the caller:

* ``scripted`` (default, the baseline): the offline fake provider answers with the case's
  ``script`` (and the demo responder writes narratives), so the run is free, deterministic
  and exercises failure handling that a real model cannot be asked to produce;
* ``configured``: the provider from the environment (LLM_PROVIDER, ...). Scripts are
  ignored and ``scripted_only`` cases are skipped. This spends provider credits;
  ``run_paced`` runs it paced, within a token budget, and resumable (pacing.py, store.py).

Scoring never asks a model for an opinion: every check is deterministic.
"""

import datetime as dt
import json
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

from app.agents.demo import demo_responder
from app.agents.nodes import WorkflowContext
from app.agents.state import WorkflowState
from app.agents.workflow import AnalysisWorkflow, build_agent_components
from app.core.config import Settings
from app.llm.base import LLMProvider, LLMResponse, LLMTask
from app.llm.errors import LLMRateLimitError, LLMTimeoutError, LLMUnavailableError
from app.llm.providers.fake import FakeLLMProvider
from app.llm.structured import LLMCallRecord
from app.services.analysis.plan import AnalysisPlan, BinaryExpression, ColumnOperand
from app.services.ml.plan import MLPlan
from evals.cases import Case, CaseFile, Expectation, NarrativeExpectation, PlanExpectation
from evals.dataset import DATASET_ID, EVAL_USER, LocalDataset
from evals.diagnostics import PlanningLog, plan_issues
from evals.pacing import DEFAULT_CALL_TOKENS, PacedProvider, Pacer
from evals.store import CaseRecord, LayerStatus, RunStore
from evals.truth import Row, TruthSpec, Value, expected_answer, expected_pairs, load_rows

Mode = Literal["scripted", "configured"]
LAYERS = ("analytics", "plan", "narrative")
_REL_TOLERANCE = 1e-9
_DEFAULT_ROUTE = {"intent": "analysis", "reason": "Evaluation case."}


# --- providers ----------------------------------------------------------------------------------


def _reply(entry: Any) -> Any:
    """A script entry as a FakeLLMProvider reply. Special forms inject failures:
    ``{"$error": "timeout" | "rate_limited" | "unavailable"}``, ``{"$refused": true}``,
    ``{"$truncated": "<text>"}`` (stopped at max_tokens), ``{"$text": "<raw text>"}``."""
    if isinstance(entry, dict) and len(entry) == 1:
        ((key, value),) = entry.items()
        if key == "$error":
            errors = {
                "timeout": LLMTimeoutError,
                "rate_limited": LLMRateLimitError,
                "unavailable": LLMUnavailableError,
            }
            return errors[value]()
        if key == "$refused":
            return LLMResponse(text="{}", stop_reason="refused")
        if key == "$truncated":
            return LLMResponse(text=str(value), stop_reason="max_tokens")
        if key == "$text":
            return str(value)
    return entry


def scripted_provider(case: Case) -> FakeLLMProvider:
    script = {task: [_reply(entry) for entry in entries] for task, entries in case.script.items()}
    script.setdefault("route", [_DEFAULT_ROUTE])
    return FakeLLMProvider(script=script, responder=demo_responder)


# --- running a case ----------------------------------------------------------------------------


def run_case(
    case: Case,
    dataset: LocalDataset,
    settings: Settings,
    provider: LLMProvider,
    *,
    planning: PlanningLog | None = None,
) -> WorkflowState:
    """``planning`` (optional) collects why each planning attempt was rejected."""
    components = build_agent_components(settings, provider=provider)
    planner, ml_planner = components.planner, components.ml_planner
    if planning is not None:
        planner, ml_planner = planning.planner(planner), planning.ml_planner(ml_planner)
    context = WorkflowContext(
        dataset_context_tool=dataset.context_tool,
        execution_tool=dataset.execution_tool,
        planner=planner,
        validate_plan=dataset.validate,
        max_planning_attempts=settings.agent_max_planning_attempts,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        ml_planner=ml_planner,  # no training tool: the ML route ends ML_UNAVAILABLE
    )
    return AnalysisWorkflow(context).run(
        owner_id=EVAL_USER, dataset_id=DATASET_ID, question=case.question
    )


# --- scoring -----------------------------------------------------------------------------------


@dataclass
class CaseResult:
    id: str
    category: str
    question: str
    skipped: bool = False
    layers: dict[str, LayerStatus] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.skipped and all(status != "fail" for status in self.layers.values())


def _close(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return bool(actual == expected)
    if isinstance(actual, int | float) and isinstance(expected, int | float):
        return math.isclose(float(actual), float(expected), rel_tol=_REL_TOLERANCE, abs_tol=1e-9)
    return bool(actual == expected)


def _key(value: Any) -> Value:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value if not isinstance(value, bool) else str(value)
    return float(value)


def score_analytics(expect: Expectation, state: WorkflowState, rows: Sequence[Row]) -> list[str]:
    if expect.result is None and not expect.checks:
        return []
    result = state.analysis_result
    if result is None:
        return ["no analysis result"]
    grouped = expect.result is not None and expect.result.group_by is not None
    names = [column.name for column in result.columns]
    answer = _answer_column(expect.result, state.analysis_plan, names)
    if answer is None:
        return ["the plan computes no column for the expected answer"]
    actual = [(_key(row[0]) if grouped else None, row[answer]) for row in result.rows]
    reasons: list[str] = []
    if expect.result is not None and expect.result.aggregate == "correlation":
        reasons += _pairs_reasons(expect.result, state, names, rows, grouped)
    if expect.result is not None:
        wanted = expected_answer(expect.result, rows)
        if expect.result.order is None:  # an unordered breakdown: compare as a mapping
            actual_map, wanted_map = dict(actual), dict(wanted)
            if set(actual_map) != set(wanted_map):
                reasons.append(
                    f"groups {sorted(map(str, actual_map))} != {sorted(map(str, wanted_map))}"
                )
            else:
                reasons += [
                    f"{key}: {actual_map[key]} != {value}"
                    for key, value in wanted_map.items()
                    if not _close(actual_map[key], value)
                ]
        elif len(actual) != len(wanted) or any(
            a[0] != w[0] or not _close(a[1], w[1]) for a, w in zip(actual, wanted, strict=False)
        ):
            reasons.append(f"answer {actual} != expected {wanted}")
    return reasons + _shape_reasons(expect, actual)


def _answer_column(
    spec: TruthSpec | None, plan: AnalysisPlan | None, names: list[str]
) -> int | None:
    """Which result column holds the answer. Found through the plan, never by the alias
    a model happened to choose: the first measure of the expected kind, the first
    correlation, or (for plain aggregates) the last column."""
    if spec is None or plan is None or (spec.measure is None and spec.aggregate != "correlation"):
        return len(names) - 1 if names else None
    if spec.measure is not None:
        aliases = [m.alias for m in plan.measures if m.kind == spec.measure.kind]
    else:
        aliases = [a.alias for a in plan.aggregations if a.function == "correlation"]
    return names.index(aliases[0]) if aliases and aliases[0] in names else None


def _pairs_reasons(
    spec: TruthSpec,
    state: WorkflowState,
    names: list[str],
    rows: Sequence[Row],
    grouped: bool,
) -> list[str]:
    """A correlation is also checked on the number of complete pairs it used."""
    plan, result = state.analysis_plan, state.analysis_result
    assert plan is not None  # noqa: S101 - checked by the caller
    assert result is not None  # noqa: S101
    alias = next(a.alias for a in plan.aggregations if a.function == "correlation")
    column = f"{alias}_pairs"
    if column not in names:
        return [f"no pair count column {column!r}"]
    actual = {(_key(row[0]) if grouped else None): row[names.index(column)] for row in result.rows}
    wanted = {key: n for key, n in expected_pairs(spec, rows).items() if key in actual}
    return [] if actual == wanted else [f"pairs {actual} != expected {wanted}"]


def _slope(points: list[tuple[float, float]]) -> float:
    """Least-squares slope of y over x (0 when x does not vary)."""
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    spread = sum((x - mean_x) ** 2 for x, _ in points)
    if spread == 0:
        return 0.0
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / spread


def _shape_reasons(expect: Expectation, actual: list[tuple[Value, Any]]) -> list[str]:
    values = [value for _, value in actual]
    points = [
        (float(key), float(value))
        for key, value in actual
        if isinstance(key, float) and isinstance(value, int | float)
    ]
    pairs = list(pairwise(values))
    reasons: list[str] = []
    for check in expect.checks:
        if check == "monotonic_increasing" and not all(b > a for a, b in pairs):
            reasons.append(f"not increasing: {values}")
        elif check == "monotonic_decreasing" and not all(b < a for a, b in pairs):
            reasons.append(f"not decreasing: {values}")
        elif check in ("increasing_trend", "decreasing_trend"):
            if len(points) < 2:
                reasons.append("a trend needs at least two numeric groups")
                continue
            slope = _slope(points)
            if (slope <= 0) if check == "increasing_trend" else (slope >= 0):
                reasons.append(f"{check} expected, slope {slope:.4f}")
    return reasons


def _plan_columns(plan: AnalysisPlan) -> set[str]:
    columns = {g.column for g in plan.group_by} | {f.column for f in plan.filters}
    columns |= {a.column for a in plan.aggregations if a.column is not None}
    columns |= {a.other_column for a in plan.aggregations if a.other_column is not None}
    columns |= {f.column for a in plan.aggregations for f in a.filters}
    columns |= set(plan.select or [])
    columns |= {o.field for o in plan.order_by}

    def walk(node: Any) -> None:
        if isinstance(node, ColumnOperand):
            columns.add(node.column)
        elif isinstance(node, BinaryExpression):
            walk(node.left)
            walk(node.right)

    for derived in plan.derived:
        walk(derived.expression)
    return columns


def _score_plan_shape(expected: PlanExpectation, plan: AnalysisPlan | None) -> list[str]:
    if plan is None:
        return ["no validated plan"]
    reasons: list[str] = []
    if expected.aggregations is not None:
        have = {(a.function, a.column) for a in plan.aggregations}
        # A correlation is symmetric: it matches whichever of its two columns is expected
        # (the other one is required by ``relevant_columns`` and checked by the analytics layer).
        matches = have | {
            (a.function, a.other_column) for a in plan.aggregations if a.function == "correlation"
        }
        missing = [a for a in expected.aggregations if tuple(a) not in matches]
        if missing:
            reasons.append(f"aggregations {sorted(have, key=str)} lack {missing}")
    if expected.group_by is not None and [g.column for g in plan.group_by] != expected.group_by:
        reasons.append(f"group_by {[g.column for g in plan.group_by]} != {expected.group_by}")
    have_filters = {(f.column, f.op) for f in plan.filters}
    if not plan.group_by:
        # Without groups, a count whose own filter selects the rows (a conditional count) is
        # the same answer as a count over filtered rows. The analytics layer checks the number.
        have_filters |= {
            (f.column, f.op) for a in plan.aggregations if a.function == "count" for f in a.filters
        }
    for flt in expected.filters:
        if tuple(flt) not in have_filters:
            reasons.append(f"filter {tuple(flt)} missing (have {sorted(have_filters)})")
    if expected.limit is not None and plan.limit != expected.limit:
        reasons.append(f"limit {plan.limit} != {expected.limit}")
    unused = [c for c in expected.relevant_columns if c not in _plan_columns(plan)]
    if unused:
        reasons.append(f"columns not used: {unused}")
    return reasons


def score_plan(expect: Expectation, state: WorkflowState, mode: Mode) -> list[str]:
    reasons: list[str] = []
    code = state.fatal_error.code if state.fatal_error is not None else None
    if state.status != expect.status or code != expect.code:
        reasons.append(f"status {state.status}/{code} != {expect.status}/{expect.code}")
    if expect.intent is not None and state.intent != expect.intent:
        reasons.append(f"intent {state.intent} != {expect.intent}")
    if expect.planning_attempts is not None and state.planning_attempts != expect.planning_attempts:
        reasons.append(f"planning attempts {state.planning_attempts} != {expect.planning_attempts}")
    if expect.plan is not None:
        # Only a plan that passed validation is described: a rejected one is the model's
        # answer, and its contents stay out of the record ("no validated plan").
        validated = state.validation_result is not None and state.validation_result.valid
        reasons += _score_plan_shape(expect.plan, state.analysis_plan if validated else None)
    missing = [w for w in expect.warnings_include if not any(w in have for have in state.warnings)]
    if missing:
        reasons.append(f"warnings lack {missing}")
    if mode == "scripted":  # injected failures exist only in scripted runs
        for task, codes in expect.call_errors.items():
            have = [c.error_code for c in state.llm_calls if c.task == task]
            if have != codes:
                reasons.append(f"{task} calls {have} != {codes}")
    return reasons


_NUMBER = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])-?\d+(?:\.\d+)?")


def _numbers_in(text: str) -> list[tuple[float, float]]:
    """(value, tolerance implied by the written precision) for each number in ``text``."""
    found = []
    for match in _NUMBER.finditer(text):
        written = match.group(0).replace(",", "")
        decimals = len(written.split(".")[1]) if "." in written else 0
        found.append((float(written), 0.5 * 10**-decimals))
    return found


def _context_numbers(expect: Expectation, state: WorkflowState, rows: Sequence[Row]) -> list[float]:
    """Numbers a summary may legitimately quote: the answer (from the ground truth), group
    keys, counts, the plan's limit and values, and numbers in the result's own warnings."""
    numbers: list[float] = [float(len(rows)), float(len(rows[0])) if rows else 0.0, 1.0, 2.0, 3.0]
    if expect.result is not None:
        for key, value in expected_answer(expect.result, rows):
            numbers += [float(x) for x in (key, value) if isinstance(x, int | float)]
    result = state.analysis_result
    if result is not None:
        numbers.append(float(result.row_count))
        numbers += [float(v) for row in result.rows for v in row if isinstance(v, int | float)]
    plan = state.analysis_plan
    if plan is not None:
        text = plan.model_dump_json()
        numbers += [value for value, _ in _numbers_in(text)]
    for warning in state.warnings:
        numbers += [value for value, _ in _numbers_in(warning)]
    return numbers


def score_narrative(
    expected: NarrativeExpectation | None,
    expect: Expectation,
    state: WorkflowState,
    rows: Sequence[Row],
) -> list[str]:
    if expected is None:
        return []
    report = state.report_data
    if report is None or report.narrative is None:
        return ["no narrative"]
    narrative = report.narrative
    text = " ".join([narrative.summary, *narrative.key_points, *narrative.caveats])
    lowered = text.lower()
    reasons: list[str] = []
    if expected.source is not None and narrative.source != expected.source:
        reasons.append(f"source {narrative.source} != {expected.source}")
    if expected.grounding is not None and narrative.grounding != expected.grounding:
        reasons.append(f"grounding {narrative.grounding} != {expected.grounding}")
    reasons += [f"does not mention {m!r}" for m in expected.mentions if m.lower() not in lowered]
    reasons += [f"contains {f!r}" for f in expected.forbidden if f.lower() in lowered]
    if expected.numbers_from_truth:
        allowed = _context_numbers(expect, state, rows)
        for value, tolerance in _numbers_in(text):
            if not any(abs(abs(value) - abs(a)) <= tolerance + 1e-9 for a in allowed):
                reasons.append(f"number {value} is not in the answer or its context")
    if expected.rejected_output_codes is not None:
        codes = [issue.code for issue in narrative.rejected_output_issues]
        if codes != expected.rejected_output_codes:
            reasons.append(f"rejected output codes {codes} != {expected.rejected_output_codes}")
    if expected.rejected_issue_kinds is not None:
        kinds = sorted({issue.kind for issue in narrative.rejected_issues})
        if kinds != sorted(expected.rejected_issue_kinds):
            reasons.append(f"rejected issue kinds {kinds} != {expected.rejected_issue_kinds}")
    return reasons


def score(case: Case, state: WorkflowState, rows: Sequence[Row], mode: Mode) -> CaseResult:
    result = CaseResult(id=case.id, category=case.category, question=case.question)
    layer_reasons = {
        "analytics": score_analytics(case.expect, state, rows),
        "plan": score_plan(case.expect, state, mode),
        "narrative": score_narrative(case.expect.narrative, case.expect, state, rows),
    }
    applicable = {
        "analytics": case.expect.result is not None or bool(case.expect.checks),
        "plan": True,
        "narrative": case.expect.narrative is not None,
    }
    for layer in LAYERS:
        if not applicable[layer]:
            result.layers[layer] = "n/a"
            continue
        reasons = layer_reasons[layer]
        result.layers[layer] = "fail" if reasons else "pass"
        result.reasons += [f"{layer}: {reason}" for reason in reasons]
    return result


# --- the suite ----------------------------------------------------------------------------------


@dataclass
class Report:
    mode: str
    provider: str
    model: str
    dataset: str
    results: list[CaseResult]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(r.passed for r in self.results)

    @property
    def skipped(self) -> int:
        return sum(r.skipped for r in self.results)

    @property
    def failed(self) -> int:
        return self.total - self.passed - self.skipped

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "provider": self.provider,
            "model": self.model,
            "dataset": self.dataset,
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "cases": [{**asdict(r), "passed": r.passed} for r in self.results],
        }

    def render(self) -> str:
        width = max(len(r.id) for r in self.results) if self.results else 10
        lines = [
            f"Evaluation: {self.total} cases | mode {self.mode} | provider {self.provider} "
            f"({self.model}) | dataset {self.dataset}",
            "",
            f"{'CASE':<{width}}  {'CATEGORY':<18} {'ANALYTICS':<9} {'PLAN':<5} "
            f"{'NARRATIVE':<9} RESULT",
        ]
        for r in self.results:
            outcome = "SKIP" if r.skipped else ("PASS" if r.passed else "FAIL")
            lines.append(
                f"{r.id:<{width}}  {r.category:<18} {r.layers.get('analytics', '-'):<9} "
                f"{r.layers.get('plan', '-'):<5} {r.layers.get('narrative', '-'):<9} {outcome}"
            )
            lines += [f"{'':<{width}}    - {reason}" for reason in r.reasons]
        categories: dict[str, list[CaseResult]] = {}
        for r in self.results:
            categories.setdefault(r.category, []).append(r)
        lines += ["", "By category:"]
        for category, members in categories.items():
            ok = sum(m.passed for m in members)
            ran = sum(not m.skipped for m in members)
            lines.append(f"  {category:<18} {ok}/{ran} passed")
        lines += [
            "",
            f"TOTAL {self.total}: {self.passed} passed, {self.failed} failed, "
            f"{self.skipped} skipped",
        ]
        return "\n".join(lines)


def run_suite(
    cases: CaseFile,
    dataset_path: Path,
    settings: Settings,
    *,
    mode: Mode = "scripted",
    provider: LLMProvider | None = None,
) -> Report:
    """Run every case; ``provider`` is required for ``configured`` mode. ``dataset_path`` is
    the default dataset; a case may name another file in the same directory."""
    dataset_for = _Datasets(dataset_path, settings)
    results: list[CaseResult] = []
    for case in cases.cases:
        if mode == "configured" and case.scripted_only:
            results.append(
                CaseResult(id=case.id, category=case.category, question=case.question, skipped=True)
            )
            continue
        case_provider = scripted_provider(case) if mode == "scripted" else provider
        assert case_provider is not None  # noqa: S101 - configured mode passes a provider
        dataset, rows = dataset_for(case)
        state = run_case(case, dataset, settings, case_provider)
        results.append(score(case, state, rows, mode))
    name = provider.name if provider is not None and mode == "configured" else "fake"
    model = provider.model if provider is not None and mode == "configured" else "scripted"
    return Report(mode=mode, provider=name, model=model, dataset=dataset_path.name, results=results)


class _Datasets:
    """The default sample file or the one a case names (same directory), each ingested and
    profiled once per run."""

    def __init__(self, default: Path, settings: Settings) -> None:
        self._default = default
        self._settings = settings
        self._loaded: dict[str, tuple[LocalDataset, list[Row]]] = {}

    def __call__(self, case: Case) -> tuple[LocalDataset, list[Row]]:
        path = self._default.parent / case.dataset if case.dataset else self._default
        if path.name not in self._loaded:
            self._loaded[path.name] = (LocalDataset(path, self._settings), load_rows(path))
        return self._loaded[path.name]


def dataset_files(cases: CaseFile, dataset_path: Path) -> list[Path]:
    """Every sample file the case file uses (``dataset_path`` is the default one)."""
    named = {case.dataset for case in cases.cases if case.dataset}
    return [dataset_path, *(dataset_path.parent / name for name in sorted(named))]


def write_json(report: Report, path: Path) -> None:
    path.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")


def select_cases(
    cases: CaseFile, *, ids: Sequence[str] = (), categories: Sequence[str] = ()
) -> CaseFile:
    """The cases with the given ids, or in the given categories (all cases if neither)."""
    unknown = sorted(set(ids) - {case.id for case in cases.cases})
    if unknown:
        raise ValueError(f"unknown case ids: {unknown}")
    chosen = [
        case
        for case in cases.cases
        if (not ids or case.id in ids) and (not categories or case.category in categories)
    ]
    if not chosen:
        raise ValueError("no case matches the selection")
    return CaseFile(dataset=cases.dataset, cases=chosen)


# --- paced real-model runs -----------------------------------------------------------------------

# A call that failed for a reason outside the model's answer (quota, network, credentials,
# the evaluation's own budget). Such a case says nothing about the model: it is not scored or
# stored, and the run stops. A refusal is the model's answer and is scored.
INTERRUPTING_CODES = frozenset(
    {
        "LLM_NOT_CONFIGURED",
        "LLM_AUTHENTICATION_FAILED",
        "LLM_TIMEOUT",
        "LLM_RATE_LIMITED",
        "LLM_UNAVAILABLE",
        "LLM_REQUEST_FAILED",
        "LLM_USAGE_LIMIT_EXCEEDED",
        "LLM_USAGE_UNAVAILABLE",
    }
)
# ... of which these may pass: the case runs once more after a pause.
TRANSIENT_CODES = frozenset({"LLM_RATE_LIMITED", "LLM_TIMEOUT", "LLM_UNAVAILABLE"})
# Calls a repair repeats once: a second plan, a regenerated summary.
_REPAIRABLE: frozenset[LLMTask] = frozenset({"plan", "ml_plan", "report"})
TOO_LARGE = (
    "not scored: the provider refused a request as larger than it accepts (HTTP 413; on "
    "Groq's free tier, larger than the whole per-minute token limit)"
)


def interruption(state: WorkflowState) -> str | None:
    return next((c.error_code for c in state.llm_calls if c.error_code in INTERRUPTING_CODES), None)


def expected_calls(case: Case) -> list[LLMTask]:
    """The calls a case normally makes, by the path its expectation describes."""
    if case.expect.intent == "unsupported":
        return ["route"]
    if case.expect.intent == "ml":
        return ["route", "ml_plan"]
    if case.expect.status == "succeeded":
        return ["route", "plan", "report"]
    return ["route", "plan"]


def most_calls(case: Case) -> list[LLMTask]:
    """With every repair: a second plan and a regenerated summary."""
    calls = expected_calls(case)
    return calls + [task for task in calls if task in _REPAIRABLE]


def case_record(
    case: Case,
    result: CaseResult,
    state: WorkflowState,
    *,
    outcome: Literal["scored", "too_large"] = "scored",
    planning: PlanningLog | None = None,
    pacing_waits_ms: Sequence[float] = (),
) -> CaseRecord:
    """``pacing_waits_ms``: how long each of the case's calls waited for the pacer, in call
    order; the recorded latency of each call is reduced by its wait."""
    # A plan is recorded only once it passed validation: a rejected one is the model's answer.
    validated = state.validation_result is not None and state.validation_result.valid
    return CaseRecord(
        id=case.id,
        category=case.category,
        question=case.question,
        outcome=outcome,
        passed=result.passed and outcome == "scored",
        layers=result.layers,
        reasons=result.reasons,
        status=state.status,
        code=state.fatal_error.code if state.fatal_error is not None else None,
        intent=state.intent,
        planning_attempts=state.planning_attempts,
        narrative=state.report_data.narrative if state.report_data is not None else None,
        calls=_without_waits(state.llm_calls, pacing_waits_ms),
        finished_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        plan=_plan_json(state.analysis_plan) if validated else None,
        ml_plan=_plan_json(state.ml_plan) if validated else None,
        sql=state.analysis_result.query.sql if state.analysis_result is not None else None,
        plan_issues=plan_issues(state, planning),
    )


def _plan_json(plan: AnalysisPlan | MLPlan | None) -> dict[str, Any] | None:
    return plan.model_dump(mode="json", exclude_none=True) if plan is not None else None


def _without_waits(
    calls: Sequence[LLMCallRecord], waits_ms: Sequence[float]
) -> list[LLMCallRecord]:
    """The calls with each one's pacing wait taken out of its latency. One wait per call, in
    order; anything else (no pacer, or an unexpected count) leaves the latencies as measured."""
    if len(waits_ms) != len(calls):
        return list(calls)
    return [
        call.model_copy(update={"latency_ms": round(max(call.latency_ms - wait, 0.0), 2)})
        for call, wait in zip(calls, waits_ms, strict=True)
    ]


def record_result(record: CaseRecord) -> CaseResult:
    """A stored case as a report row; a case too large for the provider shows as skipped."""
    return CaseResult(
        id=record.id,
        category=record.category,
        question=record.question,
        skipped=record.outcome == "too_large",
        layers=dict(record.layers),
        reasons=list(record.reasons),
    )


@dataclass
class PacedOutcome:
    report: Report  # the selected cases finished so far (earlier invocations too) + skipped
    ran: int  # cases finished by this invocation
    pending: list[str]  # selected cases still to run
    stop_reason: str | None  # why this invocation stopped before the end, if it did
    tokens: int  # spent by this invocation's finished cases
    not_scored: list[str]  # finished, but a request was too large for the provider's tier


def _silent(message: str) -> None:
    """Progress messages are dropped unless the caller passes a log."""


def run_paced(
    cases: CaseFile,
    dataset_path: Path,
    settings: Settings,
    provider: LLMProvider,
    store: RunStore,
    *,
    pacer: Pacer | None = None,
    max_cases: int | None = None,
    log: Callable[[str], None] = _silent,
) -> PacedOutcome:
    """A configured run that stores every finished case and skips those already stored, so
    the same command resumes it. With a ``pacer`` (every real provider) each call is spaced
    and charged to the daily budget, a case starts only if its worst case fits what is left
    today, and a case cut short by a transient provider failure runs once more after a pause.
    A case interrupted for good is not scored; the run stops there. A case with a request the
    provider refused as too large (HTTP 413: a limit of its tier, which waiting cannot lift) is
    stored as not scored, and the run goes on."""
    dataset_for = _Datasets(dataset_path, settings)
    paced = PacedProvider(provider, pacer) if pacer is not None else None
    llm: LLMProvider = paced if paced is not None else provider
    done = store.completed()
    todo = [case for case in cases.cases if not case.scripted_only and case.id not in done]
    ran = tokens = 0
    stop_reason: str | None = None
    for position, case in enumerate(todo, start=1):
        if max_cases is not None and ran >= max_cases:
            break
        if pacer is not None and not pacer.can_start_case():
            stop_reason = (
                f"daily token budget: {pacer.remaining_today():,} tokens left today, and a "
                f"case may need up to {pacer.limits.case_reserve:,}"
            )
            break
        log(f"[{position}/{len(todo)}] {case.id}")
        dataset, rows = dataset_for(case)
        refused, waited = _too_large_requests(paced), _waits(paced)
        planning = PlanningLog()
        state = run_case(case, dataset, settings, llm, planning=planning)
        code = interruption(state)
        if code in TRANSIENT_CODES and pacer is not None:
            log(f"  {code}")
            pacer.cool_down()
            refused, waited = _too_large_requests(paced), _waits(paced)
            planning = PlanningLog()
            state = run_case(case, dataset, settings, llm, planning=planning)
            code = interruption(state)
        waits = paced.waits_ms[waited:] if paced is not None else []  # the kept run's calls
        if _too_large_requests(paced) > refused:
            unscored = CaseResult(
                id=case.id, category=case.category, question=case.question, reasons=[TOO_LARGE]
            )
            record = case_record(
                case, unscored, state, outcome="too_large", planning=planning, pacing_waits_ms=waits
            )
            label = "NOT SCORED (a request was too large for the provider's tier)"
        elif code is not None:
            stop_reason = f"{case.id} was interrupted ({code}), so it was not scored"
            break
        else:
            result = score(case, state, rows, "configured")
            record = case_record(case, result, state, planning=planning, pacing_waits_ms=waits)
            label = "PASS" if record.passed else "FAIL"
        store.append(record)
        done[case.id] = record
        ran += 1
        tokens += record.tokens
        log(f"  {label}, {record.tokens:,} tokens")
    results = [
        CaseResult(id=case.id, category=case.category, question=case.question, skipped=True)
        if case.scripted_only
        else record_result(done[case.id])
        for case in cases.cases
        if case.scripted_only or case.id in done
    ]
    pending = [case.id for case in cases.cases if not case.scripted_only and case.id not in done]
    not_scored = [
        case.id for case in cases.cases if case.id in done and done[case.id].outcome == "too_large"
    ]
    report = Report(
        mode="configured",
        provider=provider.name,
        model=provider.model,
        dataset=dataset_path.name,
        results=results,
    )
    return PacedOutcome(report, ran, pending, stop_reason, tokens, not_scored)


def _too_large_requests(paced: PacedProvider | None) -> int:
    return paced.too_large_requests if paced is not None else 0


def _waits(paced: PacedProvider | None) -> int:
    """How many calls the paced provider has made so far (one pacing wait each)."""
    return len(paced.waits_ms) if paced is not None else 0


def dry_run(
    cases: CaseFile,
    store: RunStore,
    *,
    pacer: Pacer | None,
    max_cases: int | None = None,
) -> str:
    """What ``run_paced`` would do, without calling a model or writing anything."""
    done = store.completed()
    todo = [case for case in cases.cases if not case.scripted_only and case.id not in done]
    if max_cases is not None:
        todo = todo[:max_cases]

    def tokens(tasks: list[LLMTask]) -> int:
        return sum(
            pacer.estimate(t) if pacer is not None else DEFAULT_CALL_TOKENS[t] for t in tasks
        )

    width = max([len(case.id) for case in todo] + [4])
    lines = [
        "Dry run: no model is called and nothing is written.",
        f"Run directory: {store.directory} "
        f"({'resuming' if store.manifest_path.exists() else 'new'})",
        f"Selected {len(cases.cases)} case(s): {len(done)} already finished, "
        f"{sum(c.scripted_only for c in cases.cases)} offline-only (skipped), "
        f"{len(todo)} to run now.",
        "",
        f"{'CASE':<{width}}  CALLS (expected / at most)  TOKENS (expected / at most)",
    ]
    lines += [
        f"{case.id:<{width}}  {len(expected_calls(case)):>8} / {len(most_calls(case)):<15}  "
        f"{tokens(expected_calls(case)):>8,} / {tokens(most_calls(case)):,}"
        for case in todo
    ]
    expected = sum(tokens(expected_calls(case)) for case in todo)
    most = sum(tokens(most_calls(case)) for case in todo)
    calls = sum(len(expected_calls(case)) for case in todo)
    lines += [
        "",
        f"Expected: {calls} calls, about {expected:,} tokens "
        f"(at most {sum(len(most_calls(c)) for c in todo)} calls, {most:,} tokens).",
    ]
    if pacer is None:
        lines.append("The fake provider is not paced and has no budget (it costs nothing).")
        return "\n".join(lines)
    limits = pacer.limits
    left = pacer.remaining_today()
    fit = 0
    for case in todo:
        if left < limits.case_reserve:
            break
        left -= tokens(expected_calls(case))
        fit += 1
    lines += [
        f"Budget: {limits.daily_tokens:,} tokens per UTC day; used today "
        f"{pacer.used_today().tokens:,}; left {pacer.remaining_today():,}; a case starts only "
        f"with {limits.case_reserve:,} left.",
        f"Pacing: at most {limits.requests_per_minute} requests and "
        f"{limits.tokens_per_minute:,} tokens per minute.",
        f"About {fit} of the {len(todo)} case(s) fit in today's budget.",
    ]
    return "\n".join(lines)
