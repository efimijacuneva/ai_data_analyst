"""Deterministic answer rules applied to a valid AnalysisPlan before it runs.

The engine executes a plan exactly as written (``POST /datasets/{id}/query`` keeps that
contract). A plan produced from a *question*, however, must answer the question: these
rules close gaps where a literal plan would return a technically correct but misleading
answer. Each rule returns the adjusted plan (re-validated by the caller) and a warning
that is shown with the result, so nothing is changed silently.
"""

from pydantic import ValidationError

from app.services.analysis.plan import AnalysisPlan


def exclude_missing_group_keys(plan: AnalysisPlan) -> tuple[AnalysisPlan, list[str]]:
    """A top-N answer names groups; rows whose group key is missing are not one of them.

    For a grouped plan with a ``limit`` ("which region has the highest ...", "top 5
    products"), add an ``is_not_null`` filter for every group-by column that no filter
    references yet. Otherwise the missing values form a group of their own, which can
    rank first and become the answer. A breakdown without a limit is unchanged: there
    the missing group is information worth showing. A column the plan already filters
    on is left alone (an explicit ``is_null`` filter asks for the missing group).
    """
    if not plan.group_by or plan.limit is None:
        return plan, []
    filtered = {flt.column for flt in plan.filters}
    columns = list(dict.fromkeys(g.column for g in plan.group_by if g.column not in filtered))
    if not columns:
        return plan, []
    data = plan.model_dump(mode="json")
    data["filters"].extend({"column": column, "op": "is_not_null"} for column in columns)
    try:
        adjusted = AnalysisPlan.model_validate(data)
    except ValidationError:  # e.g. the plan already has the maximum number of filters
        return plan, []
    names = ", ".join(repr(column) for column in columns)
    return adjusted, [f"Rows with a missing {names} were excluded from this top-N result."]
