"""Deterministic answer rules applied to a valid AnalysisPlan before it runs.

The engine executes a plan exactly as written (``POST /datasets/{id}/query`` keeps that
contract). A plan produced from a *question*, however, must answer the question: these
rules close gaps where a literal plan would return a technically correct but misleading
answer. The caller re-validates an adjusted plan, and the result carries a note that
describes the plan that ran, so nothing is changed or excluded silently.
"""

from pydantic import ValidationError

from app.services.analysis.plan import AnalysisPlan, NullFilter


def _is_top_n_over_groups(plan: AnalysisPlan) -> bool:
    return bool(plan.group_by) and plan.limit is not None


def _group_columns(plan: AnalysisPlan) -> list[str]:
    return list(dict.fromkeys(group.column for group in plan.group_by))


def exclude_missing_group_keys(plan: AnalysisPlan) -> AnalysisPlan:
    """A top-N answer names groups; rows whose group key is missing are not one of them.

    For a grouped plan with a ``limit`` ("which region has the highest ...", "top 5
    products"), add an ``is_not_null`` filter for every group-by column that no filter
    references yet. Otherwise the missing values form a group of their own, which can
    rank first and become the answer. A breakdown without a limit is unchanged: there
    the missing group is information worth showing. A column the plan already filters
    on is left alone (an explicit ``is_null`` filter asks for the missing group).
    """
    if not _is_top_n_over_groups(plan):
        return plan
    filtered = {flt.column for flt in plan.filters}
    columns = [column for column in _group_columns(plan) if column not in filtered]
    if not columns:
        return plan
    data = plan.model_dump(mode="json")
    data["filters"].extend({"column": column, "op": "is_not_null"} for column in columns)
    try:
        return AnalysisPlan.model_validate(data)
    except ValidationError:  # e.g. the plan already has the maximum number of filters
        return plan


def missing_group_note(plan: AnalysisPlan) -> list[str]:
    """The note for a top-N plan that excludes missing group keys, whoever added the filter:
    this rule, or the planner itself (the planner prompt asks for the same filter)."""
    if not _is_top_n_over_groups(plan):
        return []
    excluded = {
        flt.column
        for flt in plan.filters
        if isinstance(flt, NullFilter) and flt.op == "is_not_null"
    }
    columns = [column for column in _group_columns(plan) if column in excluded]
    if not columns:
        return []
    names = ", ".join(repr(column) for column in columns)
    return [f"Rows with a missing {names} were excluded from this top-N result."]
