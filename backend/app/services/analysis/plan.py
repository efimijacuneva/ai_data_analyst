"""AnalysisPlan: the typed, allowlisted analysis DSL (ADR-007).

A plan describes *intent* (which columns, which filters, which aggregations), never
implementation. There is deliberately no field that can carry SQL, a function name,
an operator string or code: every operation is an enum member or a structured node,
and the compiler (compiler.py) is the only place SQL text is produced.

This module performs structural validation only (shape, enums, sizes, naming).
Schema-aware validation (does the column exist, is the type compatible) happens in
the compiler, against the dataset version's stored schema.
"""

import math
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

# --- Structural limits: part of the DSL contract (documented in docs/analytics-engine.md) ----
MAX_SELECT = 100
MAX_DERIVED = 10
MAX_FILTERS = 20
MAX_IN_VALUES = 100
MAX_GROUP_BY = 5
MAX_AGGREGATIONS = 20
MAX_HAVING = 10
MAX_ORDER_BY = 5
MAX_EXPRESSION_DEPTH = 4
MAX_EXPRESSION_NODES = 15
MAX_STRING_VALUE = 1000
MAX_COLUMN_REFERENCE = 256
MAX_AGGREGATION_FILTERS = 5
MAX_MEASURES = 10

# Output names chosen by the plan author: conservative on purpose (they label results).
ALIAS_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"

ColumnName = Annotated[str, StringConstraints(min_length=1, max_length=MAX_COLUMN_REFERENCE)]
Alias = Annotated[str, StringConstraints(pattern=ALIAS_PATTERN)]
TextValue = Annotated[str, StringConstraints(max_length=MAX_STRING_VALUE)]
# Strict types: "5" is never silently treated as 5, and true is never 1.
Scalar = bool | int | float | TextValue

Granularity = Literal["day", "week", "month", "quarter", "year"]
AggregateFunction = Literal[
    "count", "count_distinct", "sum", "avg", "min", "max", "stddev", "median", "percentile",
    "correlation",
]  # fmt: skip
ComparisonOp = Literal["eq", "ne", "gt", "gte", "lt", "lte"]


class _Node(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


# --- Calculated expressions (numeric arithmetic only) -------------------------------------


class ColumnOperand(_Node):
    kind: Literal["column"]
    column: ColumnName


class NumberOperand(_Node):
    kind: Literal["number"]
    value: int | float

    @field_validator("value")
    @classmethod
    def _finite(cls, value: int | float) -> int | float:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("number must be finite")
        return value


class BinaryExpression(_Node):
    kind: Literal["binary"]
    op: Literal["add", "subtract", "multiply", "divide"]
    left: "Expression"
    right: "Expression"


Expression = Annotated[
    ColumnOperand | NumberOperand | BinaryExpression, Field(discriminator="kind")
]
BinaryExpression.model_rebuild()


def expression_size(
    expression: ColumnOperand | NumberOperand | BinaryExpression,
) -> tuple[int, int]:
    """(depth, node count) of an expression tree."""
    if isinstance(expression, BinaryExpression):
        left_depth, left_nodes = expression_size(expression.left)
        right_depth, right_nodes = expression_size(expression.right)
        return 1 + max(left_depth, right_depth), 1 + left_nodes + right_nodes
    return 1, 1


class DerivedColumn(_Node):
    """A named numeric column computed per row, usable like a dataset column."""

    name: Alias
    expression: Expression

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        depth, nodes = expression_size(self.expression)
        if depth > MAX_EXPRESSION_DEPTH or nodes > MAX_EXPRESSION_NODES:
            raise ValueError(
                f"expression too complex (max depth {MAX_EXPRESSION_DEPTH}, "
                f"max {MAX_EXPRESSION_NODES} nodes)"
            )
        return self


# --- Row filters (combined with AND) ---------------------------------------------------------


class ComparisonFilter(_Node):
    column: ColumnName
    op: ComparisonOp
    value: Scalar


class InFilter(_Node):
    column: ColumnName
    op: Literal["in", "not_in"]
    values: list[Scalar] = Field(min_length=1, max_length=MAX_IN_VALUES)


class BetweenFilter(_Node):
    column: ColumnName
    op: Literal["between"]
    low: Scalar
    high: Scalar


class NullFilter(_Node):
    column: ColumnName
    op: Literal["is_null", "is_not_null"]


class TextFilter(_Node):
    column: ColumnName
    op: Literal["contains", "starts_with", "ends_with"]
    value: Annotated[str, StringConstraints(min_length=1, max_length=MAX_STRING_VALUE)]
    case_sensitive: bool = True


Filter = Annotated[
    ComparisonFilter | InFilter | BetweenFilter | NullFilter | TextFilter,
    Field(discriminator="op"),
]


# --- Grouping, aggregation, post-aggregation filters -----------------------------------------


class GroupBy(_Node):
    column: ColumnName
    granularity: Granularity | None = Field(
        default=None, description="Date/timestamp columns only: truncate to this period."
    )
    alias: Alias | None = None


class Aggregation(_Node):
    function: AggregateFunction
    column: ColumnName | None = Field(
        default=None, description="Omit only for `count` (counts rows)."
    )
    alias: Alias
    percentile: float | None = Field(
        default=None, gt=0, lt=1, description="Required for `percentile`, e.g. 0.9."
    )
    other_column: ColumnName | None = Field(
        default=None,
        description="Required for, and only for, `correlation`: the second numeric column.",
    )
    filters: list[Filter] = Field(
        default_factory=list,
        max_length=MAX_AGGREGATION_FILTERS,
        description="Conditional aggregation: only rows matching all of these (AND) count, "
        "e.g. one period or one category. Applied after the plan's row filters.",
    )

    @model_validator(mode="after")
    def _arguments(self) -> Self:
        if self.column is None and self.function != "count":
            raise ValueError(f"'{self.function}' requires a column")
        if (self.function == "percentile") != (self.percentile is not None):
            raise ValueError("'percentile' is required for, and only for, function 'percentile'")
        if (self.function == "correlation") != (self.other_column is not None):
            raise ValueError("'other_column' is required for, and only for, function 'correlation'")
        if self.function == "correlation" and self.other_column == self.column:
            raise ValueError("a correlation needs two different columns")
        return self


def correlation_pairs_alias(alias: str) -> str:
    """The output the engine adds next to a correlation: the number of complete pairs."""
    return f"{alias}_pairs"


# --- Measures: computed after aggregation, from aggregation aliases only ----------------------


class _TwoInputs(_Node):
    alias: Alias
    value: Alias = Field(description="The compared aggregation alias (e.g. the later period).")
    baseline: Alias = Field(
        description="The reference aggregation alias (e.g. the earlier period)."
    )

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if self.value == self.baseline:
            raise ValueError("'value' and 'baseline' must be different aggregations")
        return self


class DifferenceMeasure(_TwoInputs):
    """value - baseline."""

    kind: Literal["difference"]


class PercentChangeMeasure(_TwoInputs):
    """Growth: (value - baseline) / |baseline| * 100; null when the baseline is 0 or missing."""

    kind: Literal["percent_change"]


class RatioMeasure(_Node):
    """numerator / denominator (* 100 with ``percent``); null when the denominator is 0."""

    kind: Literal["ratio"]
    alias: Alias
    numerator: Alias
    denominator: Alias
    percent: bool = Field(default=False, description="Multiply by 100 (a percentage).")

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if self.numerator == self.denominator:
            raise ValueError("'numerator' and 'denominator' must be different aggregations")
        return self


class ShareOfTotalMeasure(_Node):
    """Each group's share of the total over all groups, in percent (needs group_by)."""

    kind: Literal["share_of_total"]
    alias: Alias
    of: Alias = Field(description="A `sum` or `count` aggregation alias.")


Measure = Annotated[
    RatioMeasure | ShareOfTotalMeasure | DifferenceMeasure | PercentChangeMeasure,
    Field(discriminator="kind"),
]


class HavingCondition(_Node):
    """Filter on an aggregated value, referenced by its alias."""

    aggregation: Alias
    op: ComparisonOp
    value: Scalar


class OrderBy(_Node):
    field: ColumnName = Field(
        description="A column (row queries) or an output name: group key or aggregation alias."
    )
    direction: Literal["asc", "desc"] = "asc"
    nulls: Literal["first", "last"] = "last"


# --- The plan ---------------------------------------------------------------------------------


class AnalysisPlan(_Node):
    """Row query (no aggregations) or aggregate query (aggregations, optionally grouped)."""

    select: list[ColumnName] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SELECT,
        description="Row queries only. Omit to return every column (plus derived columns).",
    )
    derived: list[DerivedColumn] = Field(default_factory=list, max_length=MAX_DERIVED)
    filters: list[Filter] = Field(default_factory=list, max_length=MAX_FILTERS)
    group_by: list[GroupBy] = Field(default_factory=list, max_length=MAX_GROUP_BY)
    aggregations: list[Aggregation] = Field(default_factory=list, max_length=MAX_AGGREGATIONS)
    having: list[HavingCondition] = Field(default_factory=list, max_length=MAX_HAVING)
    order_by: list[OrderBy] = Field(default_factory=list, max_length=MAX_ORDER_BY)
    limit: int | None = Field(default=None, ge=1)
    measures: list[Measure] = Field(
        default_factory=list,
        max_length=MAX_MEASURES,
        description="Computed by the engine after aggregation, from aggregation aliases: "
        "ratio, share_of_total, difference, percent_change.",
    )

    @model_validator(mode="after")
    def _consistent_mode(self) -> Self:
        if (self.group_by or self.having or self.measures) and not self.aggregations:
            raise ValueError("group_by, having and measures require at least one aggregation")
        if self.aggregations and self.select is not None:
            raise ValueError(
                "select applies to row queries only; aggregate queries return group keys "
                "and aggregations"
            )
        return self

    @property
    def is_aggregate(self) -> bool:
        return bool(self.aggregations)

    @property
    def value_aliases(self) -> list[str]:
        """Every computed (non-key) output, in result order: aggregations (each correlation
        followed by its pair count), then measures."""
        names: list[str] = []
        for aggregation in self.aggregations:
            names.append(aggregation.alias)
            if aggregation.function == "correlation":
                names.append(correlation_pairs_alias(aggregation.alias))
        return names + [measure.alias for measure in self.measures]

    @property
    def operation_count(self) -> int:
        """Total size of the plan, bounded by ANALYSIS_MAX_PLAN_OPERATIONS."""
        expression_nodes = sum(expression_size(d.expression)[1] for d in self.derived)
        all_filters = [*self.filters, *(f for a in self.aggregations for f in a.filters)]
        in_values = sum(len(f.values) for f in all_filters if isinstance(f, InFilter))
        return (
            len(self.select or [])
            + expression_nodes
            + len(all_filters)
            + in_values
            + len(self.group_by)
            + len(self.aggregations)
            + len(self.having)
            + len(self.order_by)
            + len(self.measures)
        )
