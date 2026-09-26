"""Phase 7 smoke test for the ML engine and the ML route of the workflow (no API key).

Standard library only (Python 3.10+). Needs the running stack including the local
MLflow server (docker compose up -d):

    python scripts/smoke_ml_workflow.py --base-url http://localhost:8000

1. uploads sample_data/churn.csv
2. trains a classifier from an explicit MLPlan (POST /datasets/{id}/models) and prints
   the candidates, the selection, the test metrics, the warnings and the MLflow run
3. reads the model back, predicts three rows (deterministic inference)
4. trains a regressor
5. asks the workflow "predict churn" (offline demo model routes it to the ML path)
6. shows rejections: unknown column, a class name instead of a model family, a
   prediction row with the wrong schema, and another user's model (404)
7. checks that the analysis route still works

Exit code 0 means every check passed.
"""

import argparse
import json
import sys
import time
from pathlib import Path

from smoke_analysis_engine import call, check, failures, login, upload_csv

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"
FEATURES = ["tenure_months", "plan", "contract", "payment_method", "monthly_charges",
            "support_tickets", "has_streaming"]  # fmt: skip


def show(title: str, value: object) -> None:
    print(f"   {title}: {json.dumps(value, default=str)[:700]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    base = parser.parse_args().base_url.rstrip("/")
    stamp = int(time.time())

    print("1. Authenticate and upload sample_data/churn.csv")
    owner = login(base, f"phase7-owner-{stamp}@example.com")
    churn = upload_csv(base, owner, SAMPLES / "churn.csv")

    print("2. Train a classifier from an explicit MLPlan")
    plan = {"task_type": "classification", "target_column": "churned", "feature_columns": FEATURES}
    started = time.perf_counter()
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/models", owner, {"plan": plan})
    check("201 trained", status == 201, f"{status} {str(body)[:300]}")
    if status != 201:
        return 1
    print(f"   trained in {time.perf_counter() - started:.1f}s (candidates in an isolated process)")
    evaluation = body["evaluation"]
    model_id = body["model_id"]
    print(f"   split {evaluation['split']}  rows used {evaluation['rows_used']}")
    for c in evaluation["candidates"]:
        print(f"   {'*' if c['selected'] else ' '} {c['model_family']:<36} "
              f"validation {evaluation['selection_metric']}={c['validation_metrics'][evaluation['selection_metric']]}")
    print(f"   selection rule: {evaluation['selection_rule']}")
    show("test metrics (selected model, test split used once)", evaluation["test_metrics"])
    show("baseline (validation)", evaluation["baseline"])
    show("warnings", [w["code"] for w in evaluation["warnings"]])
    show("top features (permutation importance)", evaluation["feature_importance"][:3])
    show("charts", [c["name"] for c in body["charts"]])
    show("MLflow", body["tracking"])
    check("three candidates compared", len(evaluation["candidates"]) == 3)
    check("test metrics are defined", evaluation["test_metrics"]["accuracy"] is not None)
    check("confusion matrix present", evaluation["confusion_matrix"] is not None)

    print("3. Read the model back and predict")
    status, info = call(base, "GET", f"/api/v1/models/{model_id}", owner)
    check("GET model 200", status == 200 and info["model_id"] == model_id, str(status))
    rows = [
        {"tenure_months": 2, "plan": "Basic", "contract": "Month-to-month", "payment_method": "Electronic check",
         "monthly_charges": 70.5, "support_tickets": 4, "has_streaming": "Yes"},
        {"tenure_months": 60, "plan": "Premium", "contract": "Two year", "payment_method": "Credit card",
         "monthly_charges": 99.0, "support_tickets": 0, "has_streaming": "No"},
        {"tenure_months": None, "plan": "Unseen plan", "contract": None, "payment_method": None,
         "monthly_charges": None, "support_tickets": None, "has_streaming": None},
    ]  # fmt: skip
    status, predictions = call(base, "POST", f"/api/v1/models/{model_id}/predictions", owner, {"rows": rows})
    check("predictions 200", status == 200, f"{status} {str(predictions)[:300]}")
    if status == 200:
        for p in predictions["predictions"]:
            show("prediction", p)
        status2, again = call(base, "POST", f"/api/v1/models/{model_id}/predictions", owner, {"rows": rows})
        check("inference is deterministic", status2 == 200 and again["predictions"] == predictions["predictions"])

    print("4. Train a regressor")
    regression = {"task_type": "regression", "target_column": "monthly_charges",
                  "feature_columns": [f for f in FEATURES if f != "monthly_charges"]}  # fmt: skip
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/models", owner, {"plan": regression})
    check("regressor trained", status == 201, str(status))
    if status == 201:
        show("selected / test metrics", [body["evaluation"]["selected_family"], body["evaluation"]["test_metrics"]])

    print('5. Workflow: "predict churn" (ML route through the agent graph)')
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/workflow", owner, {"question": "predict churn"})
    check("workflow succeeded", status == 200 and body.get("status") == "succeeded", str(status))
    if status == 200:
        print("   nodes:", " -> ".join(s["node"] for s in body["steps"]))
        check("routed to ml", body["route"] == "ml" and body["intent"] == "ml")
        show("ml_plan (from the planner, validated)", body["ml_plan"])
        show("charts", [(v["name"], v["spec"]["chart_type"]) for v in body["ml_visualizations"]])
        narrative = body["report_data"]["narrative"]
        show("narrative", narrative)
        check("grounded narrative", narrative["grounding"] == "passed")
        show("llm calls", [(c["task"], c["status"]) for c in body["llm_calls"]])

    print("6. Rejections")
    bad = dict(plan, feature_columns=["no_such_column"])
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/models", owner, {"plan": bad})
    check("unknown column -> 422 INVALID_ML_PLAN", status == 422 and body["error"]["code"] == "INVALID_ML_PLAN", str(status))
    injected = dict(plan, model_families=["sklearn.svm.SVC"])
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/models", owner, {"plan": injected})
    check("class name instead of a family -> 422", status == 422 and body["error"]["code"] == "VALIDATION_ERROR", str(status))
    status, body = call(base, "POST", f"/api/v1/models/{model_id}/predictions", owner, {"rows": [{"tenure_months": "12"}]})
    check("wrong prediction schema -> 422 INVALID_PREDICTION_INPUT",
          status == 422 and body["error"]["code"] == "INVALID_PREDICTION_INPUT", str(status))
    intruder = login(base, f"phase7-intruder-{stamp}@example.com")
    status, body = call(base, "GET", f"/api/v1/models/{model_id}", intruder)
    check("another user's model -> 404 MODEL_NOT_FOUND", status == 404 and body["error"]["code"] == "MODEL_NOT_FOUND", str(status))
    status, body = call(base, "POST", f"/api/v1/models/{model_id}/predictions", intruder, {"rows": rows[:1]})
    check("another user's model cannot predict -> 404", status == 404, str(status))

    print("7. The analysis route is unchanged")
    status, body = call(base, "POST", f"/api/v1/datasets/{churn}/workflow", owner,
                        {"question": "average monthly charges by plan"})  # fmt: skip
    check("analysis workflow succeeded", status == 200 and body.get("route") == "analysis", str(status))

    print("\nRESULT:", "ALL CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
