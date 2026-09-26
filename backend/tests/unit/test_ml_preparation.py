"""Deterministic dataset preparation: normalisation, the invalid-target rule, and the
documented hard failures and warnings."""

from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.services.ml.errors import MLDataError, MLResourceLimitError
from app.services.ml.preparation import PrepLimits, category, model_frame, prepare
from tests.ml_fakes import COLUMNS, LIMITS, plan, specs_for, synthetic_frame


def run(frame: pd.DataFrame, limits: PrepLimits = LIMITS, **plan_overrides: Any) -> Any:
    ml_plan = plan(plan_overrides.pop("task", "classification"), **plan_overrides)
    return prepare(frame, ml_plan, specs_for(ml_plan), limits)


def codes(prepared: Any) -> list[str]:
    return [w.code for w in prepared.warnings]


# --- normalisation (shared by training and inference) --------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (float("nan"), None),
        (pd.NA, None),
        (True, "true"),
        (np.bool_(False), "false"),
        (3.0, "3"),
        (3.5, "3.5"),
        (7, "7"),
        ("North", "North"),
    ],
)
def test_category_labels(value: Any, expected: str | None) -> None:
    result = category(value)
    if expected is None:
        assert isinstance(result, float)
        assert np.isnan(result)
    else:
        assert result == expected


def test_model_frame_types() -> None:
    ml_plan = plan()
    frame = pd.DataFrame(
        {
            "age": [1, None, 3],
            "income": pd.array([10, None, 30], dtype="Int64"),
            "segment": pd.array(["a", None, "b"], dtype="string"),
            "active": [True, None, False],
        }
    )

    out = model_frame(frame, specs_for(ml_plan))

    assert out["age"].dtype == np.float64
    assert out["income"].dtype == np.float64
    assert np.isnan(out["income"].iloc[1])
    assert out["segment"].dtype == object
    assert out["segment"].tolist()[0] == "a"
    assert out["active"].tolist()[0] == "true"
    assert pd.isna(out["active"].iloc[1])


# --- happy path ------------------------------------------------------------------------------


def test_prepare_classification_records_the_configuration() -> None:
    prepared = run(synthetic_frame())

    assert prepared.rows_total == 400
    assert prepared.rows_dropped == 0
    assert list(prepared.features.columns) == ["age", "income", "segment", "active"]
    assert "label" not in prepared.features.columns  # the target never becomes a feature
    assert set(prepared.class_counts) == {"no", "yes"}
    assert sum(prepared.class_counts.values()) == 400
    assert [s.kind for s in prepared.specs] == ["numeric", "numeric", "categorical", "categorical"]


def test_rows_with_invalid_targets_are_removed_and_counted() -> None:
    frame = synthetic_frame()
    frame.loc[:9, "label"] = None
    frame.loc[:4, "spend"] = np.nan
    frame.loc[5, "spend"] = np.inf

    classification = run(frame)
    regression = run(frame, task="regression")

    assert (classification.rows_dropped, len(classification.target)) == (10, 390)
    assert (regression.rows_dropped, len(regression.target)) == (6, 394)
    assert "ml_dropped_target_rows" in codes(classification)


# --- hard failures ----------------------------------------------------------------------------


def _expect(code: str, frame: pd.DataFrame, limits: PrepLimits = LIMITS, **overrides: Any) -> None:
    with pytest.raises((MLDataError, MLResourceLimitError)) as info:
        run(frame, limits, **overrides)
    assert info.value.code == code


def test_too_few_usable_rows() -> None:
    frame = synthetic_frame()
    frame.loc[40:, "label"] = None

    _expect("ML_TOO_FEW_ROWS", frame)


def test_single_class() -> None:
    frame = synthetic_frame()
    frame["label"] = "yes"

    _expect("ML_SINGLE_CLASS", frame)


def test_too_many_classes_and_tiny_classes() -> None:
    frame = synthetic_frame()
    many = frame.assign(label=[f"c{i % 30}" for i in range(len(frame))])
    tiny = frame.copy()
    tiny.loc[:4, "label"] = "rare"

    _expect("ML_TOO_MANY_CLASSES", many)
    _expect("ML_CLASS_TOO_SMALL", tiny)


def test_constant_regression_target() -> None:
    _expect("ML_CONSTANT_TARGET", synthetic_frame().assign(spend=5.0), task="regression")


def test_copy_of_the_target_is_leakage() -> None:
    frame = synthetic_frame()
    frame["segment"] = frame["label"]  # categorical copy
    regression = synthetic_frame()
    regression["age"] = regression["spend"]  # numeric copy

    _expect("ML_TARGET_LEAKAGE", frame)
    _expect("ML_TARGET_LEAKAGE", regression, task="regression")


def test_integer_coded_copy_of_a_class_label_is_leakage() -> None:
    frame = synthetic_frame()
    frame["label"] = np.where(frame["income"] > 70_000, 1, 0)

    with pytest.raises(MLDataError) as info:
        prepare(
            frame.assign(age=frame["label"].astype(float)),
            plan(),
            specs_for(plan()),
            LIMITS,
        )
    assert info.value.code == "ML_TARGET_LEAKAGE"


def test_high_cardinality_and_mostly_missing_features() -> None:
    wide = synthetic_frame()
    wide["segment"] = [f"s{i}" for i in range(len(wide))]
    empty = synthetic_frame()
    empty.loc[empty.index[:-5], "segment"] = None

    _expect("ML_HIGH_CARDINALITY", wide)
    _expect("ML_MOSTLY_MISSING_FEATURE", empty)


def test_matrix_size_limit() -> None:
    limits = PrepLimits(50, 20, 10, 50, max_matrix_cells=500)

    _expect("ML_MATRIX_TOO_LARGE", synthetic_frame(), limits)


# --- warnings -------------------------------------------------------------------------------


def test_missingness_constant_and_leakage_warnings() -> None:
    frame = synthetic_frame()
    frame.loc[frame.index % 3 != 0, "income"] = None  # ~67% missing
    frame["active"] = True  # constant
    frame["segment"] = np.where(frame["label"] == "yes", "p", "q")  # predicts the target

    found = codes(run(frame))

    assert "ml_missing_values" in found
    assert "ml_constant_feature" in found
    assert "ml_suspected_leakage" in found


def test_near_perfect_numeric_predictor_warns_for_regression() -> None:
    frame = synthetic_frame()
    frame["income"] = (frame["spend"] * 1000 + 3).round()

    assert "ml_suspected_leakage" in codes(run(frame, task="regression"))


def test_messages_contain_names_and_counts_only() -> None:
    frame = synthetic_frame()
    frame.loc[:9, "label"] = None
    frame.loc[frame.index % 2 == 0, "income"] = None

    messages = " ".join(w.message for w in run(frame).warnings)

    assert "'income'" in messages
    assert "yes" not in messages  # never a cell value


def test_every_feature_type_is_handled() -> None:
    assert {c.logical_type.value for c in COLUMNS.values()} >= {
        "float",
        "integer",
        "string",
        "boolean",
    }
