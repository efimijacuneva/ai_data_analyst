"""AnalysisPlan -> parameterised DuckDB SQL. The only place analysis SQL is written.

Security model (ADR-007, ADR-023):
  * Identifiers come only from the dataset schema (or validated aliases) and are
    always double-quoted with quotes escaped, so a column named `x"; DROP ...` is just
    an odd column name.
  * Every value from the plan is a bound, named parameter ($p1, $p2, ...). No value is
    ever interpolated into SQL text.
  * Functions, operators, aggregate names and date parts come from the fixed tables in
    this module, selected by enum members. Nothing in a plan is copied into SQL except
    through ``quote_identifier`` or a parameter.
  * Every problem found is reported (not just the first), with a stable code and a
    JSON path, so a planner can repair its plan in one round trip.
"""

import datetime as dt
import difflib
import math
from dataclasses import dataclass, field
from typing import Any, Literal

from app.services.analysis.errors import InvalidPlanError, PlanIssue
from app.services.analysis.plan import (
    Aggregation,
    AnalysisPlan,
    BetweenFilter,
    BinaryExpression,
    ColumnOperand,
    ComparisonFilter,
    DifferenceMeasure,
    Expression,
    InFilter,
    Measure,
    NullFilter,
    NumberOperand,
    PercentChangeMeasure,
    RatioMeasure,
    ShareOfTotalMeasure,
    TextFilter,
    correlation_pairs_alias,
)
from app.services.analysis.types import (
    COMPARABLE,
    NUMERIC,
    ORDERABLE,
    TEMPORAL,
    DatasetSchema,
    LogicalType,
)

DATASET_RELATION = "dataset"
BASE_RELATION = "base"

_COMPARISON_SQL = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_ARITHMETIC_SQL = {"add": "+", "subtract": "-", "multiply": "*"}
_TEXT_FUNCTION_SQL = {
    "contains": "contains",
    "starts_with": "starts_with",
    "ends_with": "ends_with",
}
_DATE_PART_SQL = {
    "day": "'day'",
    "week": "'week'",
    "month": "'month'",
    "quarter": "'quarter'",
    "year": "'year'",
}
# Input types each aggregate accepts (None: any type). No silent coercion: e.g. SUM of a
# boolean or AVG of a date is rejected rather than cast.
_AGGREGATE_INPUTS: dict[str, frozenset[LogicalType] | None] = {
    "count": None,
    "count_distinct": None,
    "sum": NUMERIC,
    "avg": NUMERIC,
    "stddev": NUMERIC,
    "median": NUMERIC,
    "percentile": NUMERIC,
    "min": ORDERABLE,
    "max": ORDERABLE,
    "correlation": NUMERIC,
}
# Measures express a share of a total: only additive aggregates make sense as the base.
_SHARE_BASES = frozenset({"sum", "count"})
PERCENT = "percent"


def quote_identifier(name: str) -> str:
    """SQL-standard identifier quoting: wrap in double quotes, double any inner quote."""
    if "\x00" in name:
        raise ValueError("identifier contains NUL")
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class CompilerLimits:
    max_result_rows: int
    max_result_columns: int
    max_plan_operations: int


@dataclass(frozen=True)
class CompiledQuery:
    """Output of the compiler; the executor accepts nothing else."""

    sql: str
    parameters: dict[str, Any]
    source_columns: tuple[str, ...]  # dataset columns to load (nothing else is read)
    output_columns: tuple[str, ...]
    mode: Literal["rows", "aggregate"]
    row_limit: int  # rows the caller may receive (the SQL fetches row_limit + 1)
    explicit_limit: bool  # True: truncation to row_limit is intended (top-N)
    output_units: dict[str, str] = field(default_factory=dict)  # e.g. {"share": "percent"}


@dataclass
class _Scope:
    """Columns visible to row-level clauses: dataset columns plus derived columns."""

    types: dict[str, LogicalType] = field(default_factory=dict)
    sql: dict[str, str] = field(default_factory=dict)


def compile_plan(
    plan: AnalysisPlan, schema: DatasetSchema, limits: CompilerLimits
) -> CompiledQuery:
    return _Compiler(plan, schema, limits).compile()


class _Compiler:
    def __init__(self, plan: AnalysisPlan, schema: DatasetSchema, limits: CompilerLimits) -> None:
        self.plan = plan
        self.schema = schema
        self.limits = limits
        self.issues: list[PlanIssue] = []
        self.parameters: dict[str, Any] = {}
        self.source_columns: set[str] = set()
        self.scope = _Scope()
        self.output_units: dict[str, str] = {}

    # --- entry point ----------------------------------------------------------------

    def compile(self) -> CompiledQuery:
        if self.plan.operation_count > self.limits.max_plan_operations:
            self._issue(
                "",
                "plan_too_complex",
                f"The plan has {self.plan.operation_count} operations; the maximum is "
                f"{self.limits.max_plan_operations}.",
            )
            raise InvalidPlanError(self.issues)

        for column in self.schema.columns:
            self.scope.types[column.name] = column.logical_type
            self.scope.sql[column.name] = quote_identifier(column.name)
        derived_sql = self._derived_columns()
        where_sql = self._filters()

        if self.plan.is_aggregate:
            select_sql, group_sql, having_sql, order_sql, outputs = self._aggregate_query()
        else:
            select_sql, order_sql, outputs = self._row_query()
            group_sql = having_sql = ""
        limit_sql = self._limit()  # last, so $pN numbering follows the clause order

        if len(outputs) > self.limits.max_result_columns:
            self._issue(
                "select" if not self.plan.is_aggregate else "aggregations",
                "too_many_columns",
                f"The result would have {len(outputs)} columns; the maximum is "
                f"{self.limits.max_result_columns}.",
            )
        if self.issues:
            raise InvalidPlanError(self.issues)

        # Assembly (S608 reviewed): every fragment below is a quote_identifier() result,
        # a fixed token from this module's tables, or a $pN placeholder. No plan text
        # reaches the SQL any other way.
        source = quote_identifier(DATASET_RELATION)
        parts = []
        if derived_sql:
            parts.append(
                f"WITH {quote_identifier(BASE_RELATION)} AS "  # noqa: S608
                f"(SELECT *, {', '.join(derived_sql)} FROM {source})"
            )
            source = quote_identifier(BASE_RELATION)
        parts.append(f"SELECT {', '.join(select_sql)} FROM {source}")  # noqa: S608
        for clause in (where_sql, group_sql, having_sql, order_sql, limit_sql):
            if clause:
                parts.append(clause)

        if not self.source_columns:
            # e.g. a bare count(*): load one column so the row count is preserved.
            self.source_columns.add(self.schema.columns[0].name)
        return CompiledQuery(
            sql="\n".join(parts),
            parameters=self.parameters,
            source_columns=tuple(n for n in self.schema.names if n in self.source_columns),
            output_columns=tuple(outputs),
            mode="aggregate" if self.plan.is_aggregate else "rows",
            row_limit=self.plan.limit or self.limits.max_result_rows,
            explicit_limit=self.plan.limit is not None,
            output_units=self.output_units,
        )

    # --- helpers --------------------------------------------------------------------------

    def _issue(self, path: str, code: str, message: str) -> None:
        self.issues.append(PlanIssue(path=path, code=code, message=message))

    def _param(self, value: Any) -> str:
        name = f"p{len(self.parameters) + 1}"
        self.parameters[name] = value
        return f"${name}"

    def _resolve(self, name: str, path: str) -> tuple[str, LogicalType] | None:
        """A dataset or derived column visible to row-level clauses."""
        if name in self.scope.types:
            if self.schema.get(name) is not None:
                self.source_columns.add(name)
            return self.scope.sql[name], self.scope.types[name]
        suggestions = difflib.get_close_matches(name, list(self.scope.types), n=3)
        hint = f" Did you mean: {', '.join(repr(s) for s in suggestions)}?" if suggestions else ""
        self._issue(path, "unknown_column", f"Unknown column {_show(name)}.{hint}")
        return None

    def _require_type(
        self, name: str, actual: LogicalType, allowed: frozenset[LogicalType], path: str, what: str
    ) -> bool:
        if actual in allowed:
            return True
        allowed_names = ", ".join(sorted(t.value for t in allowed))
        self._issue(
            path,
            "type_mismatch",
            f"{what} is not supported for column {_show(name)} of type {actual.value} "
            f"(requires: {allowed_names}).",
        )
        return False

    def _value(self, value: Any, logical_type: LogicalType, path: str) -> Any | None:
        """Check a plan value against a column type; return the value to bind, or None."""
        converted = _convert_value(value, logical_type)
        if converted is _INVALID:
            self._issue(
                path,
                "invalid_value",
                f"The value is not a valid {logical_type.value} ({_value_hint(logical_type)}).",
            )
            return None
        return converted

    # --- clauses ----------------------------------------------------------------------------

    def _derived_columns(self) -> list[str]:
        compiled: list[str] = []
        for index, derived in enumerate(self.plan.derived):
            path = f"derived[{index}]"
            if any(derived.name.casefold() == other.casefold() for other in self.scope.types):
                self._issue(
                    f"{path}.name",
                    "duplicate_name",
                    f"{_show(derived.name)} is already a column name (names are case-insensitive).",
                )
                continue
            result = self._expression(derived.expression, f"{path}.expression")
            if result is None:
                continue
            sql, logical_type = result
            compiled.append(f"{sql} AS {quote_identifier(derived.name)}")
            self.scope.types[derived.name] = logical_type
            self.scope.sql[derived.name] = quote_identifier(derived.name)
        return compiled

    def _expression(self, node: Expression, path: str) -> tuple[str, LogicalType] | None:
        if isinstance(node, NumberOperand):
            kind = LogicalType.INTEGER if isinstance(node.value, int) else LogicalType.FLOAT
            return self._param(node.value), kind
        if isinstance(node, ColumnOperand):
            column = self.schema.get(node.column)
            if column is None:
                # Derived columns may only use dataset columns (no chains between derived).
                suggestions = difflib.get_close_matches(node.column, self.schema.names, n=3)
                hint = f" Did you mean: {', '.join(map(repr, suggestions))}?" if suggestions else ""
                self._issue(
                    f"{path}.column",
                    "unknown_column",
                    f"Unknown column {_show(node.column)}.{hint}",
                )
                return None
            if not self._require_type(
                column.name, column.logical_type, NUMERIC, f"{path}.column", "Arithmetic"
            ):
                return None
            self.source_columns.add(column.name)
            return quote_identifier(column.name), column.logical_type
        assert isinstance(node, BinaryExpression)  # noqa: S101 - discriminated union
        left = self._expression(node.left, f"{path}.left")
        right = self._expression(node.right, f"{path}.right")
        if left is None or right is None:
            return None
        if node.op == "divide":
            # Division by zero yields NULL instead of an error or infinity.
            return f"({left[0]} / NULLIF({right[0]}, 0))", LogicalType.FLOAT
        both_integer = left[1] == right[1] == LogicalType.INTEGER
        result_type = LogicalType.INTEGER if both_integer else LogicalType.FLOAT
        return f"({left[0]} {_ARITHMETIC_SQL[node.op]} {right[0]})", result_type

    def _filters(self) -> str:
        conditions: list[str] = []
        for index, flt in enumerate(self.plan.filters):
            path = f"filters[{index}]"
            resolved = self._resolve(flt.column, f"{path}.column")
            if resolved is None:
                continue
            column_sql, logical_type = resolved
            condition = self._condition(flt, column_sql, logical_type, path)
            if condition is not None:
                conditions.append(condition)
        return f"WHERE {' AND '.join(conditions)}" if conditions else ""

    def _condition(
        self,
        flt: ComparisonFilter | InFilter | BetweenFilter | NullFilter | TextFilter,
        column_sql: str,
        logical_type: LogicalType,
        path: str,
    ) -> str | None:
        name = flt.column
        if isinstance(flt, NullFilter):
            return f"{column_sql} IS {'NOT ' if flt.op == 'is_not_null' else ''}NULL"
        if isinstance(flt, TextFilter):
            if not self._require_type(
                name, logical_type, frozenset({LogicalType.STRING}), f"{path}.op", f"'{flt.op}'"
            ):
                return None
            function = _TEXT_FUNCTION_SQL[flt.op]
            if flt.case_sensitive:
                return f"{function}({column_sql}, {self._param(flt.value)})"
            return f"{function}(lower({column_sql}), {self._param(flt.value.lower())})"
        if isinstance(flt, ComparisonFilter):
            allowed = COMPARABLE if flt.op in ("eq", "ne") else ORDERABLE
            if not self._require_type(name, logical_type, allowed, f"{path}.op", f"'{flt.op}'"):
                return None
            value = self._value(flt.value, logical_type, f"{path}.value")
            if value is None:
                return None
            return f"{column_sql} {_COMPARISON_SQL[flt.op]} {self._param(value)}"
        if isinstance(flt, InFilter):
            if not self._require_type(name, logical_type, COMPARABLE, f"{path}.op", f"'{flt.op}'"):
                return None
            placeholders = []
            for i, raw in enumerate(flt.values):
                value = self._value(raw, logical_type, f"{path}.values[{i}]")
                if value is not None:
                    placeholders.append(self._param(value))
            if len(placeholders) != len(flt.values):
                return None
            negation = "NOT " if flt.op == "not_in" else ""
            return f"{column_sql} {negation}IN ({', '.join(placeholders)})"
        assert isinstance(flt, BetweenFilter)  # noqa: S101 - discriminated union
        if not self._require_type(name, logical_type, ORDERABLE, f"{path}.op", "'between'"):
            return None
        low = self._value(flt.low, logical_type, f"{path}.low")
        high = self._value(flt.high, logical_type, f"{path}.high")
        if low is None or high is None:
            return None
        try:
            reversed_range = low > high
        except TypeError:  # e.g. timezone-aware vs naive timestamps
            self._issue(f"{path}.low", "invalid_value", "'low' and 'high' are not comparable.")
            return None
        if reversed_range:
            self._issue(f"{path}.low", "empty_range", "'low' must not be greater than 'high'.")
            return None
        return f"{column_sql} BETWEEN {self._param(low)} AND {self._param(high)}"

    def _limit(self) -> str:
        if self.plan.limit is not None and self.plan.limit > self.limits.max_result_rows:
            self._issue(
                "limit",
                "limit_too_large",
                f"limit must be at most {self.limits.max_result_rows}.",
            )
            return ""
        row_limit = self.plan.limit or self.limits.max_result_rows
        return f"LIMIT {self._param(row_limit + 1)}"

    # --- row queries ----------------------------------------------------------------------

    def _row_query(self) -> tuple[list[str], str, list[str]]:
        selected = self.plan.select or list(self.scope.types)
        select_sql: list[str] = []
        outputs: list[str] = []
        for index, name in enumerate(selected):
            resolved = self._resolve(name, f"select[{index}]")
            if resolved is None:
                continue
            if name.casefold() in (o.casefold() for o in outputs):
                self._issue(
                    f"select[{index}]", "duplicate_name", f"{_show(name)} is selected twice."
                )
                continue
            select_sql.append(resolved[0])
            outputs.append(name)
        order_terms = []
        for index, order in enumerate(self.plan.order_by):
            path = f"order_by[{index}]"
            resolved = self._resolve(order.field, f"{path}.field")
            if resolved is None:
                continue
            if self._require_type(order.field, resolved[1], COMPARABLE, f"{path}.field", "Sorting"):
                order_terms.append(_order_term(resolved[0], order.direction, order.nulls))
        order_sql = f"ORDER BY {', '.join(order_terms)}" if order_terms else ""
        return select_sql, order_sql, outputs

    # --- aggregate queries ------------------------------------------------------------------

    def _aggregate_query(self) -> tuple[list[str], str, str, str, list[str]]:
        select_sql: list[str] = []
        group_exprs: list[str] = []
        outputs: list[str] = []
        output_types: dict[str, LogicalType] = {}
        aggregate_sql: dict[str, str] = {}

        def add_output(name: str, path: str) -> bool:
            if name.casefold() in (o.casefold() for o in outputs):
                self._issue(path, "duplicate_name", f"Output name {_show(name)} is used twice.")
                return False
            outputs.append(name)
            return True

        for index, group in enumerate(self.plan.group_by):
            path = f"group_by[{index}]"
            resolved = self._resolve(group.column, f"{path}.column")
            if resolved is None:
                continue
            column_sql, logical_type = resolved
            if group.granularity is None:
                if not self._require_type(
                    group.column, logical_type, COMPARABLE, f"{path}.column", "Grouping"
                ):
                    continue
                expr, out_type = column_sql, logical_type
                name = group.alias or group.column
            else:
                if not self._require_type(
                    group.column, logical_type, TEMPORAL, f"{path}.granularity", "Date grouping"
                ):
                    continue
                expr = f"date_trunc({_DATE_PART_SQL[group.granularity]}, {column_sql})"
                if logical_type == LogicalType.DATE:
                    expr = f"CAST({expr} AS DATE)"  # date_trunc returns TIMESTAMP
                out_type = logical_type
                name = group.alias or f"{group.column}_{group.granularity}"
            if add_output(name, f"{path}.alias" if group.alias else f"{path}.column"):
                group_exprs.append(expr)
                select_sql.append(f"{expr} AS {quote_identifier(name)}")
                output_types[name] = out_type

        functions: dict[str, str] = {}
        for index, aggregation in enumerate(self.plan.aggregations):
            path = f"aggregations[{index}]"
            compiled = self._aggregate(aggregation, path)
            if compiled is None:
                continue
            expr, out_type, pairs_expr = compiled
            if add_output(aggregation.alias, f"{path}.alias"):
                select_sql.append(f"{expr} AS {quote_identifier(aggregation.alias)}")
                output_types[aggregation.alias] = out_type
                aggregate_sql[aggregation.alias] = expr
                functions[aggregation.alias] = aggregation.function
            if pairs_expr is not None:
                pairs = correlation_pairs_alias(aggregation.alias)
                if add_output(pairs, f"{path}.alias"):  # a clash with another output name
                    select_sql.append(f"{pairs_expr} AS {quote_identifier(pairs)}")
                    output_types[pairs] = LogicalType.INTEGER

        measure_names: set[str] = set()
        for index, measure in enumerate(self.plan.measures):
            path = f"measures[{index}]"
            compiled_measure = self._measure(
                measure, aggregate_sql, output_types, functions, bool(group_exprs), path
            )
            if compiled_measure is None:
                continue
            expr, unit = compiled_measure
            if add_output(measure.alias, f"{path}.alias"):
                select_sql.append(f"{expr} AS {quote_identifier(measure.alias)}")
                output_types[measure.alias] = LogicalType.FLOAT
                measure_names.add(measure.alias)
                if unit is not None:
                    self.output_units[measure.alias] = unit

        having_terms = []
        for index, condition in enumerate(self.plan.having):
            path = f"having[{index}]"
            if condition.aggregation in measure_names:
                self._issue(
                    f"{path}.aggregation",
                    "unsupported_measure_filter",
                    f"{_show(condition.aggregation)} is a measure; 'having' filters aggregations "
                    "only. Filter rows (or an aggregation) instead.",
                )
                continue
            if condition.aggregation not in aggregate_sql:
                self._issue(
                    f"{path}.aggregation",
                    "unknown_aggregation",
                    f"{_show(condition.aggregation)} is not an aggregation alias in this plan.",
                )
                continue
            out_type = output_types[condition.aggregation]
            allowed = COMPARABLE if condition.op in ("eq", "ne") else ORDERABLE
            if not self._require_type(
                condition.aggregation, out_type, allowed, f"{path}.op", f"'{condition.op}'"
            ):
                continue
            value = self._value(condition.value, out_type, f"{path}.value")
            if value is not None:
                having_terms.append(
                    f"{aggregate_sql[condition.aggregation]} "
                    f"{_COMPARISON_SQL[condition.op]} {self._param(value)}"
                )

        order_terms = []
        for index, order in enumerate(self.plan.order_by):
            path = f"order_by[{index}]"
            match = next((o for o in outputs if o == order.field), None)
            if match is None:
                available = (
                    f"Available: {', '.join(map(repr, outputs))}."
                    if outputs
                    else "No valid group keys or aggregations remain after the errors above."
                )
                self._issue(
                    f"{path}.field",
                    "unknown_output",
                    f"Aggregate queries can only be sorted by a group key or aggregation alias; "
                    f"{_show(order.field)} is neither. {available}",
                )
                continue
            order_terms.append(_order_term(quote_identifier(match), order.direction, order.nulls))
        if not order_terms and group_exprs:
            # Deterministic default: sort by the group keys.
            order_terms = [
                _order_term(quote_identifier(name), "asc", "last")
                for name in outputs[: len(group_exprs)]
            ]

        group_sql = f"GROUP BY {', '.join(group_exprs)}" if group_exprs else ""
        having_sql = f"HAVING {' AND '.join(having_terms)}" if having_terms else ""
        order_sql = f"ORDER BY {', '.join(order_terms)}" if order_terms else ""
        return select_sql, group_sql, having_sql, order_sql, outputs

    def _aggregate(
        self, aggregation: Aggregation, path: str
    ) -> tuple[str, LogicalType, str | None] | None:
        """(SQL, output type, pair-count SQL for a correlation) or None after issues."""
        compiled = self._aggregate_call(aggregation, path)
        if compiled is None:
            return None
        call, out_type, pairs = compiled
        condition = self._aggregation_filter(aggregation, path)
        if condition is None:
            return None
        if condition:
            call = f"{call} FILTER (WHERE {condition})"
            pairs = f"{pairs} FILTER (WHERE {condition})" if pairs is not None else None
        return call, out_type, pairs

    def _aggregation_filter(self, aggregation: Aggregation, path: str) -> str | None:
        """The conjunction of the aggregation's own filters ("" if none); None after issues."""
        conditions: list[str] = []
        ok = True
        for index, flt in enumerate(aggregation.filters):
            flt_path = f"{path}.filters[{index}]"
            resolved = self._resolve(flt.column, f"{flt_path}.column")
            if resolved is None:
                ok = False
                continue
            condition = self._condition(flt, resolved[0], resolved[1], flt_path)
            if condition is None:
                ok = False
                continue
            conditions.append(condition)
        return " AND ".join(conditions) if ok else None

    def _aggregate_call(
        self, aggregation: Aggregation, path: str
    ) -> tuple[str, LogicalType, str | None] | None:
        function, column = aggregation.function, aggregation.column
        if column is None:  # count(*) (plan validation guarantees function == "count")
            return "count(*)", LogicalType.INTEGER, None
        resolved = self._resolve(column, f"{path}.column")
        if resolved is None:
            return None
        column_sql, logical_type = resolved
        allowed = _AGGREGATE_INPUTS[function]
        if allowed is not None and not self._require_type(
            column, logical_type, allowed, f"{path}.function", f"'{function}'"
        ):
            return None
        match function:
            case "count":
                return f"count({column_sql})", LogicalType.INTEGER, None
            case "count_distinct":
                return f"count(DISTINCT {column_sql})", LogicalType.INTEGER, None
            case "sum":
                return f"sum({column_sql})", logical_type, None
            case "avg":
                return f"avg({column_sql})", LogicalType.FLOAT, None
            case "stddev":
                return f"stddev_samp({column_sql})", LogicalType.FLOAT, None
            case "median":
                return f"quantile_cont({column_sql}, 0.5)", LogicalType.FLOAT, None
            case "percentile":
                param = self._param(aggregation.percentile)
                return f"quantile_cont({column_sql}, {param})", LogicalType.FLOAT, None
            case "min":
                return f"min({column_sql})", logical_type, None
            case "max":
                return f"max({column_sql})", logical_type, None
            case "correlation":
                assert aggregation.other_column is not None  # noqa: S101 - plan validation
                other = self._resolve(aggregation.other_column, f"{path}.other_column")
                if other is None or not self._require_type(
                    aggregation.other_column,
                    other[1],
                    NUMERIC,
                    f"{path}.other_column",
                    "'correlation'",
                ):
                    return None
                # Pearson r over complete pairs; DuckDB returns NaN (-> null) when a column
                # does not vary or there are fewer than two pairs.
                return (
                    f"corr({column_sql}, {other[0]})",
                    LogicalType.FLOAT,
                    f"regr_count({column_sql}, {other[0]})",
                )
        raise AssertionError(f"unhandled aggregate {function}")  # pragma: no cover

    def _measure(
        self,
        measure: Measure,
        aggregate_sql: dict[str, str],
        output_types: dict[str, LogicalType],
        functions: dict[str, str],
        grouped: bool,
        path: str,
    ) -> tuple[str, str | None] | None:
        """(SQL, unit) of a post-aggregation measure, or None after issues.

        Inputs are aggregation aliases only, resolved to their own SQL expressions (no
        alias text reaches the SQL). Every division guards against zero with NULLIF.
        """
        if isinstance(measure, ShareOfTotalMeasure):
            inputs = {"of": measure.of}
        elif isinstance(measure, RatioMeasure):
            inputs = {"numerator": measure.numerator, "denominator": measure.denominator}
        else:
            inputs = {"value": measure.value, "baseline": measure.baseline}
        sql: dict[str, str] = {}
        for field_name, alias in inputs.items():
            if alias not in aggregate_sql:
                self._issue(
                    f"{path}.{field_name}",
                    "unknown_aggregation",
                    f"{_show(alias)} is not an aggregation alias in this plan (measures are "
                    "computed from aggregations).",
                )
                continue
            if not self._require_type(
                alias, output_types[alias], NUMERIC, f"{path}.{field_name}", f"'{measure.kind}'"
            ):
                continue
            sql[field_name] = f"CAST({aggregate_sql[alias]} AS DOUBLE)"
        if len(sql) != len(inputs):
            return None

        if isinstance(measure, ShareOfTotalMeasure):
            if not grouped:
                self._issue(
                    f"{path}.kind",
                    "invalid_measure",
                    "'share_of_total' needs group_by: a single row is always 100% of itself.",
                )
                return None
            if functions.get(measure.of) not in _SHARE_BASES:
                self._issue(
                    f"{path}.of",
                    "invalid_measure",
                    "'share_of_total' needs a 'sum' or 'count' aggregation (a share of an "
                    "average or a maximum is not meaningful).",
                )
                return None
            base = sql["of"]
            return f"{base} / NULLIF(sum({base}) OVER (), 0) * 100", PERCENT
        if isinstance(measure, RatioMeasure):
            ratio = f"{sql['numerator']} / NULLIF({sql['denominator']}, 0)"
            return (f"{ratio} * 100", PERCENT) if measure.percent else (ratio, None)
        if isinstance(measure, DifferenceMeasure):
            return f"{sql['value']} - {sql['baseline']}", None
        assert isinstance(measure, PercentChangeMeasure)  # noqa: S101 - discriminated union
        value, baseline = sql["value"], sql["baseline"]
        return f"({value} - {baseline}) / NULLIF(abs({baseline}), 0) * 100", PERCENT


# --- value conversion ---------------------------------------------------------------------------

_INVALID = object()


def _convert_value(value: Any, logical_type: LogicalType) -> Any:
    """Strict per-type conversion; returns _INVALID instead of guessing."""
    if logical_type in NUMERIC:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return _INVALID
        return value if not isinstance(value, float) or math.isfinite(value) else _INVALID
    if logical_type == LogicalType.BOOLEAN:
        return value if isinstance(value, bool) else _INVALID
    if logical_type == LogicalType.STRING:
        return value if isinstance(value, str) else _INVALID
    if logical_type in TEMPORAL and isinstance(value, str):
        try:
            if logical_type == LogicalType.DATE:
                return dt.date.fromisoformat(value) if len(value) == 10 else _INVALID
            return dt.datetime.fromisoformat(value)
        except ValueError:
            return _INVALID
    return _INVALID


def _value_hint(logical_type: LogicalType) -> str:
    return {
        LogicalType.INTEGER: "a number",
        LogicalType.FLOAT: "a number",
        LogicalType.BOOLEAN: "true or false",
        LogicalType.STRING: "a string",
        LogicalType.DATE: 'a "YYYY-MM-DD" string',
        LogicalType.TIMESTAMP: 'an ISO 8601 string, e.g. "2024-01-31T12:00:00"',
    }.get(logical_type, "no values are supported for this column type")


def _order_term(expr: str, direction: str, nulls: str) -> str:
    sort = "DESC" if direction == "desc" else "ASC"
    return f"{expr} {sort} NULLS {'FIRST' if nulls == 'first' else 'LAST'}"


def _show(name: str) -> str:
    """Quote a name for an error message, bounded in length."""
    return repr(name if len(name) <= 80 else name[:77] + "...")
