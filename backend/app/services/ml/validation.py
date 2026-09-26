"""Schema-aware validation of an MLPlan against one dataset version (no I/O).

Used twice, like the analysis validator: by the agent layer's ``ml_validator`` node
(its issues feed the bounded LLM repair loop) and again by ``MLService.train`` before
any data is read. Profile statistics sharpen the checks when available; the same
rules are re-checked on the actual data in ``preparation.py`` (profiles may be sampled
or missing).

Hard rules (documented in docs/ml-pipeline.md):

* target and features must exist (case-sensitive, like the DSL) and be distinct;
* feature types: integer, float, boolean, string. Dates, timestamps and other types
  are rejected (no date-part feature engineering yet);
* classification target: string, boolean or integer; regression target: integer or float;
* identifier-like features (profile ``is_likely_id``) are rejected: a unique key has no
  generalisable signal and invites memorisation;
* string features with more than ML_MAX_CATEGORIES distinct values are rejected;
* features that are at least 95% missing are rejected;
* classification targets with a single class or more than ML_MAX_CLASSES classes;
* at most ML_MAX_FEATURES features and ML_MAX_CANDIDATES candidate families.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.core.config import Settings
from app.services.analysis.errors import PlanIssue
from app.services.analysis.types import NUMERIC, LogicalType, logical_type_from_arrow
from app.services.ml.plan import MLPlan

MOSTLY_MISSING_PCT = 95.0

FEATURE_TYPES = NUMERIC | {LogicalType.BOOLEAN, LogicalType.STRING}
TARGET_TYPES: dict[str, frozenset[LogicalType]] = {
    "classification": frozenset({LogicalType.STRING, LogicalType.BOOLEAN, LogicalType.INTEGER}),
    "regression": NUMERIC,
}


@dataclass(frozen=True)
class MLColumn:
    """What validation may know about a column: its type and optional profile stats."""

    name: str
    dtype: str
    unique_count: int | None = None
    missing_pct: float | None = None
    is_likely_id: bool = False

    @property
    def logical_type(self) -> LogicalType:
        return logical_type_from_arrow(self.dtype)


@dataclass(frozen=True)
class MLLimits:
    max_features: int
    max_candidates: int
    max_categories: int
    max_classes: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "MLLimits":
        return cls(
            max_features=settings.ml_max_features,
            max_candidates=settings.ml_max_candidates,
            max_categories=settings.ml_max_categories,
            max_classes=settings.ml_max_classes,
        )


def ml_columns(
    column_schema: Iterable[dict[str, Any]], profile: dict[str, Any] | None
) -> list[MLColumn]:
    """Build ``MLColumn``s from a version's stored schema and (optional) profile JSON."""
    stats = {c.get("name"): c for c in (profile or {}).get("columns", [])}
    columns = []
    for column in column_schema:
        profiled = stats.get(column["name"], {})
        columns.append(
            MLColumn(
                name=column["name"],
                dtype=column["dtype"],
                unique_count=profiled.get("unique_count"),
                missing_pct=profiled.get("missing_pct"),
                is_likely_id=bool(profiled.get("is_likely_id", False)),
            )
        )
    return columns


def validate_ml_plan(
    plan: MLPlan, columns: Iterable[MLColumn], limits: MLLimits
) -> list[PlanIssue]:
    by_name = {c.name: c for c in columns}
    issues: list[PlanIssue] = []

    if len(plan.feature_columns) > limits.max_features:
        issues.append(
            PlanIssue(
                "feature_columns",
                "too_many_features",
                f"At most {limits.max_features} features are allowed; "
                f"the plan has {len(plan.feature_columns)}.",
            )
        )
    if len(plan.candidates) > limits.max_candidates:
        issues.append(
            PlanIssue(
                "model_families",
                "too_many_candidates",
                f"At most {limits.max_candidates} candidate model families may be trained; "
                f"name them explicitly in model_families.",
            )
        )

    target = by_name.get(plan.target_column)
    if target is None:
        issues.append(_unknown("target_column", plan.target_column))
    else:
        issues.extend(_target_issues(plan, target, limits))

    for index, name in enumerate(plan.feature_columns):
        column = by_name.get(name)
        path = f"feature_columns[{index}]"
        if column is None:
            issues.append(_unknown(path, name))
        else:
            issues.extend(_feature_issues(path, column, limits))
    return issues


def _unknown(path: str, name: str) -> PlanIssue:
    return PlanIssue(path, "unknown_column", f"Unknown column '{name}'.")


def _target_issues(plan: MLPlan, target: MLColumn, limits: MLLimits) -> list[PlanIssue]:
    allowed = TARGET_TYPES[plan.task_type]
    if target.logical_type not in allowed:
        kinds = ", ".join(sorted(t.value for t in allowed))
        return [
            PlanIssue(
                "target_column",
                "invalid_target_type",
                f"A {plan.task_type} target must be {kinds}; "
                f"'{target.name}' is {target.logical_type.value}.",
            )
        ]
    if plan.task_type == "classification" and target.unique_count is not None:
        if target.unique_count < 2:
            return [
                PlanIssue(
                    "target_column",
                    "single_class",
                    f"'{target.name}' has a single value; classification needs at least two.",
                )
            ]
        if target.unique_count > limits.max_classes:
            return [
                PlanIssue(
                    "target_column",
                    "too_many_classes",
                    f"'{target.name}' has {target.unique_count} distinct values; at most "
                    f"{limits.max_classes} classes are supported (use regression for a "
                    f"numeric quantity).",
                )
            ]
    return []


def _feature_issues(path: str, column: MLColumn, limits: MLLimits) -> list[PlanIssue]:
    if column.logical_type not in FEATURE_TYPES:
        return [
            PlanIssue(
                path,
                "unsupported_feature_type",
                f"'{column.name}' is {column.logical_type.value}; features must be numeric, "
                f"boolean or text categories.",
            )
        ]
    if column.is_likely_id:
        return [
            PlanIssue(
                path,
                "identifier_feature",
                f"'{column.name}' looks like an identifier (unique per row); it cannot be a "
                f"feature.",
            )
        ]
    if column.missing_pct is not None and column.missing_pct >= MOSTLY_MISSING_PCT:
        return [
            PlanIssue(
                path,
                "mostly_missing_feature",
                f"'{column.name}' is {column.missing_pct}% missing.",
            )
        ]
    if (
        column.logical_type == LogicalType.STRING
        and column.unique_count is not None
        and column.unique_count > limits.max_categories
    ):
        return [
            PlanIssue(
                path,
                "high_cardinality_feature",
                f"'{column.name}' has {column.unique_count} distinct values; at most "
                f"{limits.max_categories} categories per feature are supported.",
            )
        ]
    return []
