"""MLPlan structure (strict, allowlisted, versioned) and schema-aware plan validation."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.services.ml.plan import FAMILIES, ML_PLAN_VERSION, MLPlan
from app.services.ml.validation import MLColumn, MLLimits, ml_columns, validate_ml_plan

BASE: dict[str, Any] = {
    "task_type": "classification",
    "target_column": "churned",
    "feature_columns": ["tenure", "plan"],
}
LIMITS = MLLimits(max_features=5, max_candidates=3, max_categories=10, max_classes=4)
COLUMNS = [
    MLColumn("churned", "string", unique_count=2),
    MLColumn("tenure", "int64", unique_count=70),
    MLColumn("plan", "string", unique_count=3),
    MLColumn("price", "double", unique_count=900),
    MLColumn("signup", "date32[day]"),
    MLColumn("customer_id", "string", unique_count=1000, is_likely_id=True),
    MLColumn("city", "string", unique_count=400),
    MLColumn("notes", "string", unique_count=5, missing_pct=97.0),
    MLColumn("flag", "bool", unique_count=2),
    MLColumn("region", "string", unique_count=40),
    MLColumn("constant", "string", unique_count=1),
    MLColumn("blob", "binary"),
]


def make(**overrides: Any) -> MLPlan:
    return MLPlan.model_validate({**BASE, **overrides})


def issues(**overrides: Any) -> list[tuple[str, str]]:
    return [(i.path, i.code) for i in validate_ml_plan(make(**overrides), COLUMNS, LIMITS)]


# --- structure ---------------------------------------------------------------------------------


def test_minimal_plan_gets_versioned_defaults() -> None:
    plan = make()

    assert plan.plan_version == ML_PLAN_VERSION == "ml-plan-v1"
    assert (plan.split.test_size, plan.split.validation_size, plan.split.random_seed) == (
        0.15, 0.15, None,
    )  # fmt: skip
    assert plan.candidates == FAMILIES["classification"]
    assert plan.selection_metric == "f1_macro"
    assert make(task_type="regression", target_column="price").selection_metric == "rmse"


def test_candidates_follow_the_policy_order_not_the_given_order() -> None:
    plan = make(model_families=["hist_gradient_boosting_classifier", "logistic_regression"])

    assert plan.candidates == ("logistic_regression", "hist_gradient_boosting_classifier")


@pytest.mark.parametrize(
    "overrides",
    [
        {"task_type": "clustering"},
        {"task_type": "forecasting"},
        # arbitrary classes / imports / code instead of an enum value
        {"model_families": ["sklearn.svm.SVC"]},
        {"model_families": ["__import__('os').system('id')"]},
        {"model_families": ["xgboost"]},
        {"model_families": ["random_forest_regressor"]},  # wrong task
        {"model_families": []},
        {"model_families": ["logistic_regression", "logistic_regression"]},
        {"model_families": ["logistic_regression"] * 4},
        # extra fields: hyperparameters, code, paths, SQL
        {"hyperparameters": {"n_estimators": 10**9}},
        {"code": "import os"},
        {"artifact_path": "/etc/passwd"},
        {"sql": "SELECT 1"},
        {"split": {"test_size": 0.15, "shuffle": False}},
        # pathological splits
        {"split": {"test_size": 0.0}},
        {"split": {"test_size": 0.9}},
        {"split": {"validation_size": 0.05}},
        {"split": {"random_seed": -1}},
        {"split": {"random_seed": 2**40}},
        {"split": {"test_size": "0.2"}},  # strict: no silent coercion
        # target/feature consistency
        {"feature_columns": []},
        {"feature_columns": ["churned"]},
        {"feature_columns": ["CHURNED", "tenure"]},
        {"feature_columns": ["tenure", "Tenure"]},
        {"target_column": ""},
        {"feature_columns": ["x" * 300]},
        # metric/task mismatch
        {"evaluation": {"selection_metric": "rmse"}},
        {"evaluation": {"selection_metric": "log_loss"}},
        {"plan_version": "ml-plan-v2"},
        {"preprocessing": {"numeric_imputation": "knn"}},
    ],
)
def test_structurally_invalid_plans_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make(**overrides)


def test_plan_round_trips_through_json() -> None:
    plan = make(model_families=["random_forest_classifier"], split={"random_seed": 7})

    assert MLPlan.model_validate(json.loads(plan.model_dump_json()), strict=True) == plan


def test_json_schema_offers_only_enum_values_for_models() -> None:
    schema = json.dumps(MLPlan.model_json_schema())

    for families in FAMILIES.values():
        for family in families:
            assert f'"{family}"' in schema
    assert "sklearn" not in schema


# --- schema-aware validation --------------------------------------------------------------------


def test_valid_plan_has_no_issues() -> None:
    assert issues() == []
    assert (
        issues(task_type="regression", target_column="price", feature_columns=["tenure", "flag"])
        == []
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"target_column": "missing"}, [("target_column", "unknown_column")]),
        ({"feature_columns": ["tenure", "nope"]}, [("feature_columns[1]", "unknown_column")]),
        ({"feature_columns": ["../../etc/passwd"]}, [("feature_columns[0]", "unknown_column")]),
        ({"feature_columns": ["signup"]}, [("feature_columns[0]", "unsupported_feature_type")]),
        ({"feature_columns": ["blob"]}, [("feature_columns[0]", "unsupported_feature_type")]),
        ({"feature_columns": ["customer_id"]}, [("feature_columns[0]", "identifier_feature")]),
        ({"feature_columns": ["city"]}, [("feature_columns[0]", "high_cardinality_feature")]),
        ({"feature_columns": ["notes"]}, [("feature_columns[0]", "mostly_missing_feature")]),
        (
            {"feature_columns": ["tenure", "plan", "flag", "price", "region", "constant"]},
            [
                ("feature_columns", "too_many_features"),
                ("feature_columns[4]", "high_cardinality_feature"),
            ],
        ),
        ({"target_column": "price"}, [("target_column", "invalid_target_type")]),
        ({"target_column": "region"}, [("target_column", "too_many_classes")]),
        ({"target_column": "constant"}, [("target_column", "single_class")]),
        (
            {"task_type": "regression", "target_column": "plan", "feature_columns": ["tenure"]},
            [("target_column", "invalid_target_type")],
        ),
        (
            {"task_type": "regression", "target_column": "flag"},
            [("target_column", "invalid_target_type")],
        ),
    ],
)
def test_schema_aware_issues(overrides: dict[str, Any], expected: list[tuple[str, str]]) -> None:
    assert issues(**overrides) == expected


def test_candidate_limit_is_configurable() -> None:
    limits = MLLimits(max_features=5, max_candidates=1, max_categories=10, max_classes=4)

    found = validate_ml_plan(make(), COLUMNS, limits)

    assert [(i.path, i.code) for i in found] == [("model_families", "too_many_candidates")]
    assert validate_ml_plan(make(model_families=["logistic_regression"]), COLUMNS, limits) == []


def test_messages_name_columns_but_never_values() -> None:
    found = validate_ml_plan(make(feature_columns=["city"]), COLUMNS, LIMITS)

    assert "'city'" in found[0].message
    assert "400" in found[0].message  # a count, not a value


def test_ml_columns_merge_schema_with_profile_statistics() -> None:
    schema = [{"name": "a", "dtype": "string"}, {"name": "b", "dtype": "int64"}]
    profile = {
        "columns": [{"name": "a", "unique_count": 3, "missing_pct": 1.5, "is_likely_id": True}]
    }

    a, b = ml_columns(schema, profile)

    assert (a.unique_count, a.missing_pct, a.is_likely_id) == (3, 1.5, True)
    assert (b.unique_count, b.missing_pct, b.is_likely_id) == (None, None, False)
    assert ml_columns(schema, None)[0].unique_count is None


def test_ml_planner_output_envelope_is_consistent() -> None:
    from app.agents.outputs import MLPlannerOutput

    with pytest.raises(ValidationError, match="requires a plan"):
        MLPlannerOutput.model_validate({"decision": "plan", "plan": None, "reason": None})
    with pytest.raises(ValidationError, match="must not include a plan"):
        MLPlannerOutput.model_validate({"decision": "cannot_plan", "plan": BASE, "reason": "r"})
