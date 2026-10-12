"""The LangGraph workflow end to end over HTTP, as a background job: submit (202) ->
the worker's runner (run inline by the test queue) -> graph -> AnalysisEngine -> result.

Expected values are recomputed from the original CSVs with the csv module.
"""

import csv
import logging
import statistics
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agents.demo import demo_responder
from app.core.config import Settings
from app.db.database import Database
from app.llm.errors import LLMTimeoutError
from app.llm.providers.fake import FakeLLMProvider
from app.main import create_app
from app.services.analysis.service import AnalysisEngine
from app.services.storage.s3 import S3ObjectStorage
from app.workers.runner import JobRunner
from tests.factories import PASSWORD, register_and_login, upload
from tests.job_fakes import InlineJobQueue, ask, failed, submit_job, succeeded

pytestmark = pytest.mark.integration


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.fixture
def owner(api_client: TestClient) -> dict[str, str]:
    return register_and_login(api_client, "analyst@example.com")


@pytest.fixture
def uploaded(api_client: TestClient, owner: dict[str, str], sample_data_dir: Path) -> Any:
    cache: dict[str, str] = {}

    def _get(name: str) -> str:
        if name not in cache:
            response = upload(
                api_client, owner, (sample_data_dir / name).read_bytes(), filename=name
            )
            assert response.status_code == 201, response.text
            cache[name] = response.json()["dataset"]["id"]
        return cache[name]

    return _get


def ok(job_result: dict[str, Any]) -> dict[str, Any]:
    body = succeeded(job_result)
    assert body["status"] == "succeeded"
    # Every demo answer's narrative must pass the grounding check on the real data.
    assert body["report_data"]["narrative"]["grounding"] == "passed", body["warnings"]
    return body


# --- sales --------------------------------------------------------------------------------------


def test_total_revenue_by_category(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    expected: dict[str, float] = defaultdict(float)
    for row in _rows(sample_data_dir / "sales.csv"):
        expected[row["product_category"]] += float(row["revenue"])
    top = max(expected, key=lambda k: expected[k])
    bottom = min(expected, key=lambda k: expected[k])

    body = ok(ask(api_client, owner, uploaded("sales.csv"), "Total revenue by category?"))

    # 1. the plan the LLM planner produced (default provider: the offline demo model)
    assert (body["intent"], body["planner"]) == ("analysis", "llm")
    assert body["analysis_plan"]["group_by"] == [
        {"column": "product_category", "granularity": None, "alias": None}
    ]
    assert body["validation"] == {"valid": True, "issues": [], "attempt": 1}
    # 2. the engine's result, checked against the CSV
    result = body["analysis_result"]
    assert {r[0]: r[1] for r in result["rows"]} == pytest.approx(dict(expected))
    assert result["rows"][0][0] == top
    # 3. the visualization spec
    spec = body["visualization_spec"]
    assert (spec["chart_type"], spec["x"], spec["y"]) == ("bar", "product_category", ["revenue"])
    # 4. the report data
    report = body["report_data"]
    metrics = {m["label"]: m for m in report["key_metrics"]}
    assert metrics["Highest sum of revenue"]["group"] == {"product_category": top}
    assert metrics["Highest sum of revenue"]["value"] == pytest.approx(expected[top])
    assert metrics["Lowest sum of revenue"]["group"] == {"product_category": bottom}
    assert report["dataset"]["dataset_name"] == "sales"
    assert report["provenance"]["sql"].startswith('SELECT "product_category"')
    # 5. the grounded narrative
    narrative = report["narrative"]
    assert (narrative["source"], narrative["grounding"]) == ("llm", "passed")
    assert top in " ".join(narrative["key_points"])
    assert [s["node"] for s in body["steps"]] == [
        "orchestrator", "dataset_context", "analysis_planner", "analysis_validator",
        "analysis_executor", "visualization_planner", "report_preparation",
        "report_narrative", "complete",
    ]  # fmt: skip
    # 6. usage metadata of the three LLM calls (fake provider: estimated token counts)
    calls = body["llm_calls"]
    assert [(c["task"], c["status"], c["provider"]) for c in calls] == [
        ("route", "ok", "fake"), ("plan", "ok", "fake"), ("report", "ok", "fake"),
    ]  # fmt: skip
    assert all(c["usage"]["total"] > 0 and c["latency_ms"] >= 0 for c in calls)
    assert {c["prompt_version"] for c in calls} == {"router-v3", "planner-v4", "report-v4"}


def test_monthly_revenue_trend_is_a_line_chart(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    months = {r["order_date"][:7] for r in _rows(sample_data_dir / "sales.csv")}

    body = ok(ask(api_client, owner, uploaded("sales.csv"), "monthly revenue trend"))

    assert body["analysis_result"]["row_count"] == len(months) == 24
    assert body["visualization_spec"]["chart_type"] == "line"
    assert body["visualization_spec"]["x"] == "month"


def test_average_order_value_key_figures(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    revenues = [float(r["revenue"]) for r in _rows(sample_data_dir / "sales.csv")]

    body = ok(ask(api_client, owner, uploaded("sales.csv"), "average order value"))

    metrics = {m["field"]: m["value"] for m in body["report_data"]["key_metrics"]}
    assert metrics["average_order_value"] == pytest.approx(sum(revenues) / len(revenues))
    assert metrics["orders"] == len(revenues)
    assert body["visualization_spec"]["chart_type"] == "table"


# --- customers / churn ------------------------------------------------------------------------


def test_customers_by_region(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    expected = Counter(r["region"] for r in _rows(sample_data_dir / "customers.csv"))

    body = ok(ask(api_client, owner, uploaded("customers.csv"), "customers by region"))

    assert dict(map(tuple, body["analysis_result"]["rows"])) == dict(expected)
    assert body["analysis_result"]["rows"][0][0] == expected.most_common(1)[0][0]


def test_churned_customers_by_contract(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    expected = Counter(
        r["contract"] for r in _rows(sample_data_dir / "churn.csv") if r["churned"] == "Yes"
    )

    body = ok(ask(api_client, owner, uploaded("churn.csv"), "churned customers by contract"))

    assert dict(map(tuple, body["analysis_result"]["rows"])) == dict(expected)
    assert body["analysis_result"]["rows"][0][0] == "Month-to-month"


def test_average_monthly_charges_by_plan(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    by_plan: dict[str, list[float]] = defaultdict(list)
    for row in _rows(sample_data_dir / "churn.csv"):
        by_plan[row["plan"]].append(float(row["monthly_charges"]))

    body = ok(ask(api_client, owner, uploaded("churn.csv"), "average monthly charges by plan"))

    assert {r[0]: r[1] for r in body["analysis_result"]["rows"]} == pytest.approx(
        {plan: sum(v) / len(v) for plan, v in by_plan.items()}
    )


def test_row_query_becomes_a_scatter_and_reports_truncation(
    api_client: TestClient, owner: dict[str, str], uploaded: Any
) -> None:
    body = ok(ask(api_client, owner, uploaded("churn.csv"), "tenure vs monthly charges"))

    assert body["analysis_result"]["row_count"] == 500
    assert body["analysis_result"]["truncated"] is True
    assert body["visualization_spec"]["chart_type"] == "scatter"
    assert "The result was cut to the plan's limit (top-N)." in body["warnings"]


# --- failures ---------------------------------------------------------------------------------


def test_unsupported_question_is_rejected_before_any_query(
    api_client: TestClient, owner: dict[str, str], uploaded: Any
) -> None:
    failure = failed(
        ask(api_client, owner, uploaded("sales.csv"), "which region should we expand into")
    )

    assert failure["code"] == "UNSUPPORTED_REQUEST"
    assert failure["status"] == "planning_failed"
    # Rejected by intent routing, before the dataset is even read.
    assert [s["node"] for s in failure["steps"]] == ["orchestrator", "handle_failure"]
    assert [c["task"] for c in failure["llm_calls"]] == ["route"]


def test_plan_invalid_for_this_dataset_is_rejected_by_the_validator(
    api_client: TestClient, owner: dict[str, str], uploaded: Any
) -> None:
    # A sales question against the customers dataset: no revenue/product_category columns.
    details = failed(ask(api_client, owner, uploaded("customers.csv"), "total revenue by category"))

    # Default AGENT_MAX_PLANNING_ATTEMPTS=2: one repair round, then a final error.
    assert details["code"] == "PLANNING_ATTEMPTS_EXHAUSTED"
    assert details["status"] == "validation_failed"
    assert details["node"] == "analysis_validator"
    assert [c["attempt"] for c in details["llm_calls"] if c["task"] == "plan"] == [1, 2]
    assert {(i["path"], i["code"]) for i in details["issues"]} >= {
        ("group_by[0].column", "unknown_column"),
        ("aggregations[0].column", "unknown_column"),
    }
    assert details["analysis_plan"]["aggregations"][0]["column"] == "revenue"
    assert [s["node"] for s in details["steps"]][-2:] == ["analysis_validator", "handle_failure"]


def test_other_users_dataset_is_404_without_details(api_client: TestClient, uploaded: Any) -> None:
    sales = uploaded("sales.csv")
    intruder = register_and_login(api_client, "intruder@example.com")

    response = submit_job(api_client, intruder, sales, "total revenue by category")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DATASET_NOT_FOUND"
    assert response.json()["error"]["details"] is None


def test_missing_version_is_404(
    api_client: TestClient, owner: dict[str, str], uploaded: Any
) -> None:
    response = submit_job(
        api_client,
        owner,
        uploaded("sales.csv"),
        "total revenue by category",
        version_id=str(uuid.uuid4()),
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DATASET_VERSION_NOT_FOUND"


def _client(
    settings: Settings,
    database: Database,
    storage: S3ObjectStorage,
    provider: FakeLLMProvider | None = None,
) -> Any:
    runner = JobRunner(database=database, storage=storage, settings=settings, provider=provider)
    queue = InlineJobQueue(runner, max_retries=settings.celery_task_max_retries)
    return TestClient(create_app(settings, database, storage, job_queue=queue))


def test_engine_result_limit_surfaces_as_execution_failure(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    settings = db_settings.model_copy(update={"analysis_max_result_rows": 3})
    with _client(settings, database, storage) as client:
        headers = register_and_login(client, "limits@example.com")
        dataset = upload(
            client,
            headers,
            (sample_data_dir / "customers.csv").read_bytes(),
            filename="customers.csv",
        )
        dataset_id = dataset.json()["dataset"]["id"]
        failure = failed(ask(client, headers, dataset_id, "customers by region"))

    assert (failure["code"], failure["status"]) == ("RESULT_TOO_LARGE", "execution_failed")


def test_workflow_requires_authentication(api_client: TestClient, uploaded: Any) -> None:
    response = submit_job(api_client, {}, uploaded("sales.csv"), "x")

    assert response.status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"job_type": "analysis", "question": ""},
        {"job_type": "analysis", "question": "x" * 2001},
        {"job_type": "analysis", "question": "q", "sql": "SELECT 1"},
        # plans come from the planner only
        {"job_type": "analysis", "question": "q", "plan": {"select": ["revenue"]}},
        {"job_type": "analysis", "question": "q", "user_id": str(uuid.uuid4())},
        {"question": "q"},  # the job type is required
        {"job_type": "shell", "question": "q"},  # a closed enum, never a task name
        {"job_type": "jobs.run_analysis", "question": "q"},
    ],
)
def test_request_body_is_strict(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, body: dict[str, Any]
) -> None:
    response = api_client.post(
        f"/api/v1/datasets/{uploaded('sales.csv')}/jobs", headers=owner, json=body
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# --- boundaries & hygiene ------------------------------------------------------------------------


def test_the_workflow_executes_through_analysis_engine_exactly_once(
    api_client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    original = AnalysisEngine.run

    def spy(self: AnalysisEngine, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(AnalysisEngine, "run", spy)
    sales = uploaded("sales.csv")

    body = ok(ask(api_client, owner, sales, "top customers"))

    assert len(calls) == 1
    assert str(calls[0]["dataset_id"]) == sales
    assert str(calls[0]["version_id"]) == body["report_data"]["dataset"]["version_id"]


def test_response_and_logs_hold_no_secrets(
    api_client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sales = uploaded("sales.csv")
    token = owner["Authorization"].removeprefix("Bearer ")
    private_question = "confidential question about Acme merger plans"

    with caplog.at_level(logging.INFO):
        body = ok(ask(api_client, owner, sales, "total revenue by category"))
        failed(ask(api_client, owner, sales, private_question))

    rendered = str(body)
    for secret in (token, PASSWORD, "hashed_password", "Bearer"):
        assert secret not in rendered
    server_logs = "\n".join(
        f"{r.getMessage()} {r.__dict__}" for r in caplog.records if r.name.startswith("app.")
    )
    assert private_question not in server_logs
    assert "Electronics" not in server_logs  # no result values
    assert token not in server_logs
    completed = [r for r in caplog.records if r.getMessage() == "workflow_completed"]
    assert [r.__dict__["status"] for r in completed] == ["succeeded", "planning_failed"]
    assert all("question" not in r.__dict__ for r in completed)


def test_unexpected_node_failure_is_a_generic_failure(
    api_client: TestClient,
    owner: dict[str, str],
    uploaded: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agents import nodes

    def broken(**kwargs: Any) -> None:
        raise RuntimeError("stack detail: /app/app/agents/report.py line 42")

    monkeypatch.setattr(nodes, "build_report_data", broken)

    body = ask(api_client, owner, uploaded("sales.csv"), "total revenue by category")

    failure = failed(body)
    assert failure["code"] == "UNEXPECTED_NODE_FAILURE"
    assert failure["message"] == "An unexpected error occurred in the analysis workflow."
    # for support: the workflow id; nothing internal (no node, steps, plans or calls)
    assert (failure["kind"], failure["node"], failure["steps"]) == ("internal", None, [])
    assert "stack detail" not in str(body)
    assert "Traceback" not in str(body)


# --- LLM configuration over HTTP ---------------------------------------------------------------


def test_provider_timeout_fails_the_job_with_safe_details(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    fake = FakeLLMProvider(script={"route": [LLMTimeoutError()]})
    settings = db_settings.model_copy(update={"celery_task_max_retries": 0})
    with _client(settings, database, storage, provider=fake) as client:
        headers = register_and_login(client, "timeout@example.com")
        dataset = upload(
            client, headers, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
        )
        failure = failed(ask(client, headers, dataset.json()["dataset"]["id"], "total revenue"))

    assert (failure["code"], failure["status"]) == ("LLM_TIMEOUT", "failed")
    assert failure["message"] == "The language model did not respond in time."
    [call] = failure["llm_calls"]
    assert (call["task"], call["status"], call["error_code"]) == ("route", "error", "LLM_TIMEOUT")


def test_deterministic_planner_needs_no_llm(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    settings = db_settings.model_copy(update={"agent_planner": "deterministic"})
    with _client(settings, database, storage) as client:
        headers = register_and_login(client, "no-llm@example.com")
        dataset = upload(
            client, headers, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
        )
        body = succeeded(ask(client, headers, dataset.json()["dataset"]["id"], "top customers"))

    assert (body["planner"], body["intent"], body["llm_calls"]) == ("deterministic", "analysis", [])
    assert body["report_data"]["narrative"]["source"] == "fact_only"


# --- answer rules -------------------------------------------------------------------------------


def test_top_region_is_never_the_missing_region(
    db_settings: Settings, database: Database, storage: S3ObjectStorage, sample_data_dir: Path
) -> None:
    """Regression: 66 sales rows have no region, and as a group they have the highest average
    order value. "Which region ..." must name a region, not the missing group."""
    per_region: dict[str, list[float]] = defaultdict(list)
    for row in _rows(sample_data_dir / "sales.csv"):
        per_region[row["region"]].append(float(row["revenue"]))
    averages = {region: sum(v) / len(v) for region, v in per_region.items()}
    assert max(averages, key=lambda k: averages[k]) == ""  # the trap is in the data
    named = {region: value for region, value in averages.items() if region}
    best = max(named, key=lambda k: named[k])

    plan = {  # the plan a model wrote for this question, without a missing-value filter
        "group_by": [{"column": "region"}],
        "aggregations": [{"function": "avg", "column": "revenue", "alias": "avg_revenue"}],
        "order_by": [{"field": "avg_revenue", "direction": "desc"}],
        "limit": 1,
    }
    fake = FakeLLMProvider(
        script={
            "route": [{"intent": "analysis", "reason": "Ranks regions by an average."}],
            "plan": [{"decision": "plan", "plan": plan, "reason": None}],
        },
        responder=demo_responder,  # the report: the fact-only narrative of the facts
    )
    with _client(db_settings, database, storage, provider=fake) as client:
        headers = register_and_login(client, "ranking@example.com")
        dataset = upload(
            client, headers, (sample_data_dir / "sales.csv").read_bytes(), filename="sales.csv"
        )
        body = succeeded(
            ask(
                client,
                headers,
                dataset.json()["dataset"]["id"],
                "Which region has the highest average order value?",
            )
        )

    assert body["analysis_result"]["rows"] == [[best, pytest.approx(named[best])]]
    assert {"column": "region", "op": "is_not_null"} in body["analysis_plan"]["filters"]
    assert 'WHERE "region" IS NOT NULL' in body["report_data"]["provenance"]["sql"]
    assert "Rows with a missing 'region' were excluded from this top-N result." in body["warnings"]
    metrics = {m["label"]: m for m in body["report_data"]["key_metrics"]}
    assert metrics["Highest avg of revenue"]["group"] == {"region": best}
    assert body["report_data"]["narrative"]["grounding"] in ("passed", "not_applicable")


# --- shares, growth and correlation (computed by the engine, recomputed here from the CSVs) -----


def _revenue_by(sample_data_dir: Path, key: str) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for row in _rows(sample_data_dir / "sales.csv"):
        totals[row[key]] += float(row["revenue"])
    return totals


def _columns(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in body["analysis_result"]["columns"]}


def test_share_of_revenue_by_category(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    revenue = _revenue_by(sample_data_dir, "product_category")
    total = sum(revenue.values())

    body = ok(ask(api_client, owner, uploaded("sales.csv"), "Share of revenue by category?"))

    rows = body["analysis_result"]["rows"]
    assert {r[0]: r[2] for r in rows} == pytest.approx(
        {k: v / total * 100 for k, v in revenue.items()}
    )
    assert [r[2] for r in rows] == sorted((r[2] for r in rows), reverse=True)
    assert sum(r[2] for r in rows) == pytest.approx(100.0)
    assert _columns(body)["revenue_share"]["unit"] == "percent"
    assert _columns(body)["revenue"]["unit"] is None
    spec = body["visualization_spec"]
    assert (spec["chart_type"], spec["x"], spec["y"]) == (
        "bar",
        "product_category",
        ["revenue_share"],
    )
    metrics = {m["label"]: m for m in body["report_data"]["key_metrics"]}
    top = max(revenue, key=lambda k: revenue[k])
    assert metrics["Highest share of total sum of revenue (%)"]["group"] == {
        "product_category": top
    }
    assert "OVER ()" in body["report_data"]["provenance"]["sql"]  # computed by DuckDB


def test_percentage_of_revenue_from_electronics(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    revenue = _revenue_by(sample_data_dir, "product_category")
    expected = revenue["Electronics"] / sum(revenue.values()) * 100

    body = ok(
        ask(api_client, owner, uploaded("sales.csv"), "Percentage of revenue from Electronics")
    )

    [row] = body["analysis_result"]["rows"]
    assert row == [
        pytest.approx(revenue["Electronics"]),
        pytest.approx(sum(revenue.values())),
        pytest.approx(expected),
    ]
    assert _columns(body)["electronics_share"]["unit"] == "percent"
    assert body["analysis_plan"]["aggregations"][0]["filters"] == [
        {"column": "product_category", "op": "eq", "value": "Electronics"}
    ]


def test_revenue_growth_from_2024_to_2025(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    by_year: dict[str, float] = defaultdict(float)
    for row in _rows(sample_data_dir / "sales.csv"):
        by_year[row["order_date"][:4]] += float(row["revenue"])
    growth = (by_year["2025"] - by_year["2024"]) / abs(by_year["2024"]) * 100

    body = ok(ask(api_client, owner, uploaded("sales.csv"), "Revenue growth from 2024 to 2025"))

    [row] = body["analysis_result"]["rows"]
    values = dict(zip([c["name"] for c in body["analysis_result"]["columns"]], row, strict=True))
    assert values["revenue_2024"] == pytest.approx(by_year["2024"])
    assert values["revenue_2025"] == pytest.approx(by_year["2025"])
    assert values["revenue_change"] == pytest.approx(by_year["2025"] - by_year["2024"])
    assert values["revenue_growth"] == pytest.approx(growth)
    assert 10 < growth < 20  # the sample data: 293,299.19 -> 328,910.51, i.e. 12.14%
    assert _columns(body)["revenue_growth"]["unit"] == "percent"
    assert body["visualization_spec"]["chart_type"] == "table"
    labels = [m["label"] for m in body["report_data"]["key_metrics"]]
    assert "change from revenue_2024 to revenue_2025 (%)" in labels


def test_correlation_between_tenure_and_monthly_charges(
    api_client: TestClient, owner: dict[str, str], uploaded: Any, sample_data_dir: Path
) -> None:
    rows = _rows(sample_data_dir / "churn.csv")
    pairs = [
        (float(r["tenure_months"]), float(r["monthly_charges"]))
        for r in rows
        if r["tenure_months"] and r["monthly_charges"]
    ]
    expected = statistics.correlation(*zip(*pairs, strict=True))

    body = ok(
        ask(
            api_client,
            owner,
            uploaded("churn.csv"),
            "Correlation between tenure and monthly charges",
        )
    )

    assert body["analysis_result"]["rows"] == [[pytest.approx(expected), len(pairs)]]
    metrics = {m["label"]: m["value"] for m in body["report_data"]["key_metrics"]}
    strength = metrics["Strength of the correlation of monthly_charges and tenure_months"]
    assert strength.split()[0] in {"negligible", "weak", "moderate", "strong"}
    assert (
        "A correlation describes how two columns move together; it is not evidence that one "
        "changes the other."
    ) in body["warnings"]
