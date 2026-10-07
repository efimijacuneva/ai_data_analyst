"""Deterministic descriptions of a plan's computed outputs, and notes about its result.

* ``describe_output``: a readable label for every computed output (aggregations, correlation
  pair counts, measures), shared by the key metrics and the chart title.
* ``correlation_strength``: a fixed verbal scale for a correlation coefficient, so a narrative
  can say "strong positive" from a fact instead of judging it.
* ``result_notes``: warnings derived from the computed result after execution: measures that
  could not be computed (zero or missing denominator/baseline), negative growth baselines,
  undefined or thinly supported correlations, and the standard correlation caveat. Each is a
  fact the narrative may repeat; none is produced by a model.
"""

from app.services.analysis.plan import (
    Aggregation,
    AnalysisPlan,
    DifferenceMeasure,
    Measure,
    NullFilter,
    PercentChangeMeasure,
    RatioMeasure,
    ShareOfTotalMeasure,
    correlation_pairs_alias,
)
from app.services.analysis.results import AnalysisResult, JsonScalar

MAX_LABEL_LENGTH = 300
MIN_RELIABLE_PAIRS = 10
# Worded without causal terms on purpose: the grounding check rejects those in any narrative.
CORRELATION_CAVEAT = (
    "A correlation describes how two columns move together; it is not evidence that one "
    "changes the other."
)
_MISSING_REASON = {
    "ratio": "the denominator was zero or missing",
    "share_of_total": "the total was zero or missing",
    "difference": "a compared value was missing (no matching rows)",
    "percent_change": "the baseline was zero or missing",
}


def _clip(text: str) -> str:
    return text if len(text) <= MAX_LABEL_LENGTH else text[: MAX_LABEL_LENGTH - 1] + "…"


def _aggregation_label(aggregation: Aggregation) -> str:
    if aggregation.function == "correlation":
        return f"correlation of {aggregation.column} and {aggregation.other_column}"
    label = f"{aggregation.function.replace('_', ' ')} of {aggregation.column or 'rows'}"
    # Conditional aggregations of the same column differ only by their filters: name them.
    return f"{label} ({aggregation.alias})" if aggregation.filters else label


def _measure_label(measure: Measure, plan: AnalysisPlan) -> str:
    if isinstance(measure, ShareOfTotalMeasure):
        return f"share of total {describe_output(plan, measure.of)} (%)"
    if isinstance(measure, RatioMeasure):
        if measure.percent:
            return f"{measure.numerator} as % of {measure.denominator}"
        return f"ratio of {measure.numerator} to {measure.denominator}"
    if isinstance(measure, DifferenceMeasure):
        return f"difference: {measure.value} minus {measure.baseline}"
    assert isinstance(measure, PercentChangeMeasure)  # noqa: S101 - discriminated union
    return f"change from {measure.baseline} to {measure.value} (%)"


def describe_output(plan: AnalysisPlan, alias: str) -> str:
    """A readable label for a computed output; the alias itself if it is not one."""
    for aggregation in plan.aggregations:
        if aggregation.alias == alias:
            return _clip(_aggregation_label(aggregation))
        if (
            aggregation.function == "correlation"
            and correlation_pairs_alias(aggregation.alias) == alias
        ):
            return _clip(f"complete pairs for the {_aggregation_label(aggregation)}")
    for measure in plan.measures:
        if measure.alias == alias:
            return _clip(_measure_label(measure, plan))
    return alias


def correlation_strength(value: JsonScalar) -> str:
    """|r| < 0.1 negligible, < 0.3 weak, < 0.5 moderate, otherwise strong; plus the sign."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "undefined"
    size = abs(value)
    if size < 0.1:
        return "negligible"
    strength = "weak" if size < 0.3 else "moderate" if size < 0.5 else "strong"
    return f"{strength} {'positive' if value > 0 else 'negative'}"


def correlation_aggregations(plan: AnalysisPlan) -> list[Aggregation]:
    return [a for a in plan.aggregations if a.function == "correlation"]


def result_notes(plan: AnalysisPlan, result: AnalysisResult) -> list[str]:
    """Warnings about the computed values; empty for plans without measures or correlations."""
    index = {column.name: i for i, column in enumerate(result.columns)}
    rows = result.rows
    grouped = any(name not in plan.value_aliases for name in index)

    def scope(count: int) -> str:
        return f" for {count} of {len(rows)} groups" if grouped else ""

    def column(alias: str) -> list[JsonScalar]:
        return [row[index[alias]] for row in rows] if alias in index else []

    notes: list[str] = []
    for measure in plan.measures:
        values = column(measure.alias)
        missing = sum(value is None for value in values)
        if missing:
            notes.append(
                f"Could not compute {describe_output(plan, measure.alias)}{scope(missing)}: "
                f"{_MISSING_REASON[measure.kind]}."
            )
        if isinstance(measure, PercentChangeMeasure):
            negative = sum(isinstance(v, int | float) and v < 0 for v in column(measure.baseline))
            if negative:
                where = f" in {negative} of {len(rows)} groups" if grouped else ""
                notes.append(
                    f"The baseline {measure.baseline} is negative{where}; the change is "
                    "relative to its absolute value."
                )
    if any(isinstance(m, ShareOfTotalMeasure) for m in plan.measures):
        excluded = sorted(
            {f.column for f in plan.filters if isinstance(f, NullFilter) and f.op == "is_not_null"}
            & {g.column for g in plan.group_by}
        )
        if excluded:
            names = ", ".join(repr(name) for name in excluded)
            notes.append(f"Shares are of the total over rows with a known {names}.")

    correlations = correlation_aggregations(plan)
    for aggregation in correlations:
        label = _aggregation_label(aggregation)
        coefficients = column(aggregation.alias)
        pairs = column(correlation_pairs_alias(aggregation.alias))
        undefined = sum(value is None for value in coefficients)
        if undefined:
            notes.append(
                f"The {label} is undefined{scope(undefined)}: fewer than two complete pairs, "
                "or a column that does not vary."
            )
        thin = [
            n
            for r, n in zip(coefficients, pairs, strict=False)
            if r is not None and isinstance(n, int) and n < MIN_RELIABLE_PAIRS
        ]
        if thin:
            basis = (
                f"fewer than {MIN_RELIABLE_PAIRS} complete pairs{scope(len(thin))}"
                if grouped
                else f"only {thin[0]} complete pairs"
            )
            notes.append(f"The {label} is based on {basis}; treat it with caution.")
    if correlations:
        notes.append(CORRELATION_CAVEAT)
    return notes
