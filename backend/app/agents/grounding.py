"""Deterministic grounding: the report narrative may only state what the facts say.

``report_facts`` builds the single payload the report writer sees (question, dataset
summary, plan, bounded result preview, key metrics, visualization, warnings). The
checker verifies generated text against *that same payload*:

* **numbers** - every number in the text (``1,234.5``, ``1.2M``, ``45%``, ``-3``) must
  match a number in the facts, allowing only the rounding its written precision
  implies (``1.2M`` covers 1,150,000-1,250,000; ``179.97`` must be 179.965-179.975).
  Percentages are compared both as written and divided by 100. Computed numbers
  (shares, differences, growth) are therefore rejected: the facts do not contain them.
* **dates** - ISO dates (``2024-01`` / ``2024-01-15``) must prefix a date string in the
  facts; years/months/days also count as numbers.
* **categories** - quoted strings, and capitalised words that do not start a sentence,
  must occur in the facts' vocabulary (every string in the payload).
* **unsupported claims** - causal, predictive, correlational and prescriptive phrasing
  is rejected: the engine computes descriptive results only. For an ML report
  the verb family "predict..." is allowed, because describing what a
  trained model predicts is the fact being reported; causal, future-tense ("will"),
  correlational and prescriptive claims stay forbidden. Likewise, "correlat..." wording is
  allowed only when the analysis computed a correlation (the coefficient is then a fact);
  causal wording ("because", "causes", "drives", "leads to") never is.

Limitations (documented in docs/agents.md): the checker is lexical. It cannot tell
whether a correct number is attributed to the right category, it does not check
numbers written as words or categories at the start of a sentence, and phrase lists
are English-only. Its failure mode is conservative: a rejected narrative is
regenerated once, then replaced by the deterministic fact-only narrative.
"""

import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from app.agents.report import GroundingIssue, ReportData

MAX_ISSUES = 20
_REL_EPSILON = 1e-9

_DATE = re.compile(
    r"(?<![\w-])(\d{4})-(\d{2})(?:-(\d{2}))?(?:[T ]\d{2}:\d{2}(?::\d{2})?)?(?![\w-])"
)
_NUMBER = re.compile(
    r"(?<![\w.,])(?P<sign>[-\u2212])?(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?P<frac>\.\d+)?"
    r"(?:\s?(?P<suffix>%|percent\b|k\b|K\b|M\b|B\b|bn\b|thousand\b|million\b|billion\b))?"
    r"(?![\w])"
)
_MULTIPLIERS = {
    "k": 1e3, "K": 1e3, "thousand": 1e3, "M": 1e6, "million": 1e6,
    "B": 1e9, "bn": 1e9, "billion": 1e9,
}  # fmt: skip
_QUOTED = re.compile(r"[\"\u201c\u201d]([^\"\u201c\u201d]{1,100})[\"\u201c\u201d]")
_CAPITALISED = re.compile(r"\b[A-Z][a-zA-Z]*(?:['\u2019-][A-Za-z]+)*\b")
_SENTENCE_START = re.compile(r"(?:^\s*|[.!?:;\n]\s*|[.!?:;]\s*[\"'(\u201c]\s*)$")
_WORD = re.compile(r"[a-z0-9]+")
_ALWAYS_ALLOWED_WORDS = frozenset(
    {
        "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "monday", "tuesday",
        "wednesday", "thursday", "friday", "saturday", "sunday", "i",
    }
)  # fmt: skip
_UNSUPPORTED_CLAIMS = re.compile(
    r"\b(?:because|due to|caus(?:e|es|ed|ing)|driven by|drives?|leads? to|led to|"
    r"as a result|thanks to|attributabl\w*|will|forecast\w*|predict\w*|expected to|"
    r"likely to|projected|correlat\w*|associated with|relationship between|should|"
    r"recommend\w*)\b",
    re.IGNORECASE,
)


# --- the facts payload ---------------------------------------------------------------------


def report_facts(report: ReportData) -> dict[str, Any]:
    """Everything the report writer may use - and nothing else (no rows beyond the preview).

    Floats are tidied to ``FACT_SIGNIFICANT_DIGITS`` (see ``tidy_numbers``), so the writer
    quotes readable numbers; the stored result and the key metrics keep full precision.
    """
    facts = _ml_facts(report) if report.ml is not None else _analysis_facts(report)
    return cast(dict[str, Any], tidy_numbers(facts))


# Enough for any figure a sentence quotes; never fewer than two decimals (cents survive).
FACT_SIGNIFICANT_DIGITS = 6


def tidy_numbers(node: Any) -> Any:
    """Round every finite float to FACT_SIGNIFICANT_DIGITS (44.11631944444444 -> 44.1163)."""
    if isinstance(node, float):
        if node == 0 or not math.isfinite(node):
            return node
        digits = math.floor(math.log10(abs(node))) + 1
        return round(node, max(2, FACT_SIGNIFICANT_DIGITS - digits))
    if isinstance(node, dict):
        return {key: tidy_numbers(value) for key, value in node.items()}
    if isinstance(node, list):
        return [tidy_numbers(item) for item in node]
    return node


def _analysis_facts(report: ReportData) -> dict[str, Any]:
    result = report.result
    assert result is not None  # noqa: S101 - analysis reports always carry a result
    assert report.plan is not None  # noqa: S101
    return {
        "question": report.question,
        "dataset": {
            "name": report.dataset.dataset_name,
            "row_count": report.dataset.row_count,
            "column_count": report.dataset.column_count,
        },
        "plan": report.plan.model_dump(mode="json", exclude_defaults=True),
        "result": {
            "columns": [
                {"name": c.name, "type": c.type.value, **({"unit": c.unit} if c.unit else {})}
                for c in result.columns
            ],
            "row_count": result.row_count,
            "rows_shown": len(result.preview_rows),
            "truncated": result.truncated,
            "rows": result.preview_rows,
        },
        "key_metrics": [m.model_dump(mode="json", exclude_none=True) for m in report.key_metrics],
        "visualization": (
            {"chart_type": report.visualization.chart_type, "title": report.visualization.title}
            if report.visualization
            else None
        ),
        "warnings": report.warnings,
    }


def _ml_facts(report: ReportData) -> dict[str, Any]:
    """ML facts: the evaluation summary only (no rows, no model internals, no ids)."""
    assert report.ml is not None  # noqa: S101
    return {
        "question": report.question,
        "dataset": {
            "name": report.dataset.dataset_name,
            "row_count": report.dataset.row_count,
            "column_count": report.dataset.column_count,
        },
        "ml": report.ml.model_dump(mode="json"),
        "key_metrics": [m.model_dump(mode="json", exclude_none=True) for m in report.key_metrics],
        "visualization": (
            {"chart_type": report.visualization.chart_type, "title": report.visualization.title}
            if report.visualization
            else None
        ),
        "warnings": report.warnings,
    }


@dataclass
class FactVocabulary:
    numbers: list[float] = field(default_factory=list)
    dates: set[str] = field(default_factory=set)
    strings: list[str] = field(default_factory=list)  # lower-cased
    words: set[str] = field(default_factory=set)

    @classmethod
    def from_facts(cls, facts: Any) -> "FactVocabulary":
        vocabulary = cls()
        for value in _leaves(facts):
            vocabulary._add(value)
        return vocabulary

    def _add(self, value: Any) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, int | float):
            if math.isfinite(value):
                self.numbers.append(float(value))
            return
        text = str(value)
        lowered = text.lower()
        self.strings.append(lowered)
        self.words.update(_WORD.findall(lowered))
        for match in _DATE.finditer(text):
            self.dates.add(match.group(0).replace(" ", "T"))
            self.numbers.extend(float(part) for part in match.groups() if part)
        remainder = _DATE.sub(" ", text)
        self.numbers.extend(number.value for number in _numbers(remainder))


def _leaves(node: Any) -> Iterator[Any]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _leaves(value)
    elif isinstance(node, list | tuple):
        for item in node:
            yield from _leaves(item)
    else:
        yield node


# --- the checks --------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Number:
    text: str
    value: float
    tolerance: float
    percent: bool


def _numbers(text: str) -> Iterator[_Number]:
    for match in _NUMBER.finditer(text):
        integer, fraction, suffix = match["int"], match["frac"] or "", match["suffix"] or ""
        decimals = len(fraction) - 1 if fraction else 0
        multiplier = _MULTIPLIERS.get(suffix, 1.0)
        magnitude = float(Decimal(integer.replace(",", "") + fraction)) * multiplier
        yield _Number(
            text=match.group(0).strip(),
            value=-magnitude if match["sign"] else magnitude,
            tolerance=0.5 * 10.0**-decimals * multiplier,
            percent=suffix in ("%", "percent"),
        )


def _number_matches(number: _Number, facts: Iterable[float]) -> bool:
    candidates = [(abs(number.value), number.tolerance)]
    if number.percent:
        candidates.append((abs(number.value) / 100, number.tolerance / 100))
    for fact in facts:
        target = abs(fact)
        for value, tolerance in candidates:
            if abs(value - target) <= tolerance + _REL_EPSILON * max(1.0, target):
                return True
    return False


def check_grounding(
    texts: Iterable[str],
    vocabulary: FactVocabulary,
    *,
    allow_predictive: bool = False,
    allow_correlation: bool = False,
) -> list[GroundingIssue]:
    issues: list[GroundingIssue] = []
    for text in texts:
        issues.extend(_check_text(text, vocabulary, allow_predictive, allow_correlation))
    return issues[:MAX_ISSUES]


def _check_text(
    text: str, vocabulary: FactVocabulary, allow_predictive: bool, allow_correlation: bool
) -> Iterator[GroundingIssue]:
    for match in _DATE.finditer(text):
        written = match.group(0).replace(" ", "T")
        if not any(date.startswith(written) for date in vocabulary.dates):
            yield _issue("date", written, "This date does not appear in the analysis result.")

    for number in _numbers(_DATE.sub(" ", text)):
        if not _number_matches(number, vocabulary.numbers):
            yield _issue(
                "number",
                number.text,
                "This number does not appear in the analysis result (computed or invented "
                "numbers are not allowed).",
            )

    for match in _QUOTED.finditer(text):
        quoted = match.group(1).strip().lower()
        if quoted and not any(quoted in string for string in vocabulary.strings):
            yield _issue("category", match.group(1), "This value does not appear in the result.")

    for match in _CAPITALISED.finditer(text):
        word = match.group(0)
        if word.isupper() or _SENTENCE_START.search(text[: match.start()]):
            continue  # acronyms and sentence-initial words are not checked (limitation)
        parts = _WORD.findall(word.lower())
        if all(part in vocabulary.words or part in _ALWAYS_ALLOWED_WORDS for part in parts):
            continue
        yield _issue("category", word, "This name does not appear in the analysis result.")

    for match in _UNSUPPORTED_CLAIMS.finditer(text):
        word = match.group(0).lower()
        if allow_predictive and word.startswith("predict"):
            continue
        if allow_correlation and word.startswith("correlat"):
            continue
        yield _issue(
            "unsupported_claim",
            match.group(0),
            "Causal, predictive, correlational or prescriptive statements are not supported "
            "by a descriptive analysis.",
        )


def _issue(kind: str, text: str, message: str) -> GroundingIssue:
    return GroundingIssue.model_validate({"kind": kind, "text": text[:100], "message": message})
