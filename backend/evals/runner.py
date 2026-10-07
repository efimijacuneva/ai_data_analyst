"""Run the evaluation cases through the real workflow and score them in three layers.

Each case runs the production LangGraph workflow (router, planner, validator with the answer
rules, engine, visualization, report, grounded narrative) against ``LocalDataset``. Only the
language model is chosen by the caller:

* ``scripted`` (default, the baseline): the offline fake provider answers with the case's
  ``script`` (and the demo responder writes narratives), so the run is free, deterministic
  and exercises failure handling that a real model cannot be asked to produce;
* ``configured``: the provider from the environment (LLM_PROVIDER, ...). Scripts are
  ignored and ``scripted_only`` cases are skipped. This spends provider credits.

Scoring never asks a model for an opinion: every check is deterministic.
"""

import json
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

from app.agents.demo import demo_responder
from app.agents.nodes import WorkflowContext
from app.agents.state import WorkflowState
from app.agents.workflow import AnalysisWorkflow, build_agent_components
from app.core.config import Settings
from app.llm.base import LLMProvider, LLMResponse
from app.llm.errors import LLMRateLimitError, LLMTimeoutError, LLMUnavailableError
from app.llm.providers.fake import FakeLLMProvider
from app.services.analysis.plan import AnalysisPlan, BinaryExpression, ColumnOperand
from evals.cases import Case, CaseFile, Expectation, NarrativeExpectation, PlanExpectation
from evals.dataset import DATASET_ID, EVAL_USER, LocalDataset
from evals.truth import Row, TruthSpec, Value, expected_answer, expected_pairs, load_rows

Mode = Literal["scripted", "configured"]
LayerStatus = Literal["pass", "fail", "n/a"]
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
    case: Case, dataset: LocalDataset, settings: Settings, provider: LLMProvider
) -> WorkflowState:
    components = build_agent_components(settings, provider=provider)
    context = WorkflowContext(
        dataset_context_tool=dataset.context_tool,
        execution_tool=dataset.execution_tool,
        planner=components.planner,
        validate_plan=dataset.validate,
        max_planning_attempts=settings.agent_max_planning_attempts,
        router=components.router,
        report_writer=components.report_writer,
        llm_calls=components.llm_calls,
        ml_planner=components.ml_planner,  # no training tool: the ML route ends ML_UNAVAILABLE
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
        missing = [a for a in expected.aggregations if tuple(a) not in have]
        if missing:
            reasons.append(f"aggregations {sorted(have, key=str)} lack {missing}")
    if expected.group_by is not None and [g.column for g in plan.group_by] != expected.group_by:
        reasons.append(f"group_by {[g.column for g in plan.group_by]} != {expected.group_by}")
    have_filters = {(f.column, f.op) for f in plan.filters}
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
        reasons += _score_plan_shape(expect.plan, state.analysis_plan)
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
    loaded: dict[str, tuple[LocalDataset, list[Row]]] = {}

    def dataset_for(case: Case) -> tuple[LocalDataset, list[Row]]:
        path = dataset_path.parent / case.dataset if case.dataset else dataset_path
        if path.name not in loaded:  # each file is ingested and profiled once
            loaded[path.name] = (LocalDataset(path, settings), load_rows(path))
        return loaded[path.name]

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


def write_json(report: Report, path: Path) -> None:
    path.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")
