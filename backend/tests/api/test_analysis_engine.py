"""The analytical engine end to end: sample CSV -> upload -> Parquet in S3 -> DuckDB.

Expected values are computed independently from the original CSV files with the csv
module and plain Python arithmetic (no DuckDB, no pyarrow).
"""

import csv
import logging
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services.storage.s3 import S3ObjectStorage
from tests.factories import DATASETS, register_and_login, upload

pytestmark = pytest.mark.integration


def _csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.fixture
def owner(api_client: TestClient) -> dict[str, str]:
    return register_and_login(api_client, "analyst@example.com")


@pytest.fixture
def upload_sample(api_client: TestClient, owner: dict[str, str], sample_data_dir: Path) -> Any:
    def _upload(name: str) -> str:
        response = upload(api_client, owner, (sample_data_dir / name).read_bytes(), filename=name)
        assert response.status_code == 201, response.text
        return str(response.json()["dataset"]["id"])

    return _upload


def query(
    client: TestClient, headers: dict[str, str], dataset_id: str, plan: dict[str, Any], **extra: Any
) -> Any:
    return client.post(
        f"{DATASETS}/{dataset_id}/query", headers=headers, json={"plan": plan, **extra}
    )


def ok(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# --- sales.csv -----------------------------------------------------------------------------------


def test_revenue_by_category(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    expected: dict[str, float] = defaultdict(float)
    for row in _csv_rows(sample_data_dir / "sales.csv"):
        expected[row["product_category"]] += float(row["revenue"])

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "group_by": [{"column": "product_category"}],
                "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
                "order_by": [{"field": "revenue", "direction": "desc"}],
            },
        )
    )

    assert [c["name"] for c in body["columns"]] == ["product_category", "revenue"]
    assert [c["type"] for c in body["columns"]] == ["string", "float"]
    top_category = max(expected, key=lambda k: expected[k])
    assert body["rows"][0][0] == top_category  # "Which category generated the most revenue?"
    assert {r[0]: r[1] for r in body["rows"]} == pytest.approx(dict(expected))
    assert body["row_count"] == len(expected)
    assert body["truncated"] is False


def test_monthly_revenue_trend_for_2024(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    expected: dict[str, float] = defaultdict(float)
    for row in _csv_rows(sample_data_dir / "sales.csv"):
        if row["order_date"].startswith("2024"):
            expected[row["order_date"][:7] + "-01"] += float(row["revenue"])

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "filters": [
                    {
                        "column": "order_date",
                        "op": "between",
                        "low": "2024-01-01",
                        "high": "2024-12-31",
                    }
                ],
                "group_by": [{"column": "order_date", "granularity": "month", "alias": "month"}],
                "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
            },
        )
    )

    assert [r[0] for r in body["rows"]] == sorted(expected)  # 12 months, chronological
    assert [r[1] for r in body["rows"]] == pytest.approx([expected[m] for m in sorted(expected)])
    assert body["columns"][0]["type"] == "date"


def test_overall_statistics_and_null_handling(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    rows = _csv_rows(sample_data_dir / "sales.csv")
    revenues = [float(r["revenue"]) for r in rows]

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "aggregations": [
                    {"function": "count", "alias": "orders"},
                    {"function": "count", "column": "region", "alias": "with_region"},
                    {"function": "count_distinct", "column": "customer_id", "alias": "customers"},
                    {"function": "avg", "column": "revenue", "alias": "avg_order_value"},
                    {"function": "min", "column": "order_date", "alias": "first_order"},
                    {"function": "max", "column": "order_date", "alias": "last_order"},
                ]
            },
        )
    )

    [[orders, with_region, customers, aov, first, last]] = body["rows"]
    assert orders == len(rows)
    assert with_region == sum(1 for r in rows if r["region"])  # NULL regions not counted
    assert with_region < orders
    assert customers == len({r["customer_id"] for r in rows})
    assert aov == pytest.approx(sum(revenues) / len(revenues))
    assert (first, last) == (min(r["order_date"] for r in rows), max(r["order_date"] for r in rows))


def test_filtering_and_null_filters(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    rows = _csv_rows(sample_data_dir / "sales.csv")

    north = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "filters": [{"column": "region", "op": "eq", "value": "North"}],
                "aggregations": [{"function": "sum", "column": "revenue", "alias": "revenue"}],
            },
        )
    )
    missing = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "filters": [{"column": "region", "op": "is_null"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
        )
    )

    assert north["rows"][0][0] == pytest.approx(
        sum(float(r["revenue"]) for r in rows if r["region"] == "North")
    )
    assert missing["rows"] == [[sum(1 for r in rows if not r["region"])]]


def test_top_n_rows_are_sorted_and_marked_truncated(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    top = sorted(_csv_rows(sample_data_dir / "sales.csv"), key=lambda r: -float(r["revenue"]))[:5]

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "select": ["order_id", "revenue"],
                "order_by": [{"field": "revenue", "direction": "desc"}, {"field": "order_id"}],
                "limit": 5,
            },
        )
    )

    assert [r[1] for r in body["rows"]] == pytest.approx([float(r["revenue"]) for r in top])
    assert body["truncated"] is True
    assert body["row_limit"] == 5


def test_derived_column(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    rows = _csv_rows(sample_data_dir / "sales.csv")
    per_unit = [float(r["revenue"]) / int(r["quantity"]) for r in rows]

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "derived": [
                    {
                        "name": "revenue_per_unit",
                        "expression": {
                            "kind": "binary",
                            "op": "divide",
                            "left": {"kind": "column", "column": "revenue"},
                            "right": {"kind": "column", "column": "quantity"},
                        },
                    }
                ],
                "aggregations": [
                    {"function": "avg", "column": "revenue_per_unit", "alias": "avg_unit_revenue"}
                ],
            },
        )
    )

    assert body["rows"][0][0] == pytest.approx(sum(per_unit) / len(per_unit))


def test_unbounded_row_result_is_refused(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")  # 5,010 rows > the 1,000-row cap

    response = query(api_client, owner, sales, {"select": ["order_id"]})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "RESULT_TOO_LARGE"


def test_empty_result(api_client: TestClient, owner: dict[str, str], upload_sample: Any) -> None:
    sales = upload_sample("sales.csv")
    plan: dict[str, Any] = {
        "filters": [{"column": "region", "op": "eq", "value": "Atlantis"}],
        "aggregations": [
            {"function": "count", "alias": "orders"},
            {"function": "sum", "column": "revenue", "alias": "revenue"},
        ],
    }

    body = ok(query(api_client, owner, sales, plan))

    assert body["rows"] == [[0, None]]


# --- customers.csv / churn.csv -------------------------------------------------------------------


def test_customers_per_region(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    customers = upload_sample("customers.csv")
    rows = _csv_rows(sample_data_dir / "customers.csv")
    expected = Counter(r["region"] for r in rows)

    body = ok(
        query(
            api_client,
            owner,
            customers,
            {
                "group_by": [{"column": "region"}],
                "aggregations": [{"function": "count", "alias": "customers"}],
                "order_by": [{"field": "customers", "direction": "desc"}],
                "limit": 1,
            },
        )
    )

    assert body["rows"] == [[expected.most_common(1)[0][0], expected.most_common(1)[0][1]]]
    assert body["truncated"] is True  # 5 regions, top-1 requested


def test_churn_rate_by_contract(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    churn = upload_sample("churn.csv")
    rows = _csv_rows(sample_data_dir / "churn.csv")
    totals = Counter(r["contract"] for r in rows)
    churned = Counter(r["contract"] for r in rows if r["churned"] == "Yes")
    group = [{"column": "contract"}]
    count = [{"function": "count", "alias": "n"}]

    all_rows = ok(query(api_client, owner, churn, {"group_by": group, "aggregations": count}))
    yes_rows = ok(
        query(
            api_client,
            owner,
            churn,
            {
                "filters": [{"column": "churned", "op": "eq", "value": "Yes"}],
                "group_by": group,
                "aggregations": count,
            },
        )
    )

    assert dict(map(tuple, all_rows["rows"])) == dict(totals)
    assert dict(map(tuple, yes_rows["rows"])) == dict(churned)
    rates = {k: churned[k] / totals[k] for k in totals}
    assert rates["Month-to-month"] > rates["Two year"]  # the known ground truth


def test_churn_statistics_with_missing_values(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    churn = upload_sample("churn.csv")
    rows = _csv_rows(sample_data_dir / "churn.csv")
    charges = [float(r["total_charges"]) for r in rows if r["total_charges"]]
    tenure = sorted(int(r["tenure_months"]) for r in rows)
    position = 0.9 * (len(tenure) - 1)
    lower = int(position)
    p90 = tenure[lower] + (tenure[min(lower + 1, len(tenure) - 1)] - tenure[lower]) * (
        position - lower
    )

    body = ok(
        query(
            api_client,
            owner,
            churn,
            {
                "aggregations": [
                    {"function": "count", "column": "total_charges", "alias": "with_charges"},
                    {"function": "avg", "column": "total_charges", "alias": "avg_charges"},
                    {
                        "function": "percentile",
                        "column": "tenure_months",
                        "percentile": 0.9,
                        "alias": "p90",
                    },
                ]
            },
        )
    )

    [[with_charges, avg_charges, tenure_p90]] = body["rows"]
    assert with_charges == len(charges) < len(rows)  # new subscribers have no total yet
    assert avg_charges == pytest.approx(sum(charges) / len(charges))
    assert tenure_p90 == pytest.approx(p90)


# --- versions, validation, authorization ---------------------------------------------------------


def test_version_selection(
    api_client: TestClient, owner: dict[str, str], sample_data_dir: Path
) -> None:
    first = upload(api_client, owner, (sample_data_dir / "sales.csv").read_bytes()).json()
    dataset_id, v1 = first["dataset"]["id"], first["version"]["id"]
    small = b"order_id,revenue\n1,5.0\n2,7.0\n"
    upload(api_client, owner, small, data={"dataset_id": dataset_id})
    plan = {"aggregations": [{"function": "count", "alias": "n"}]}

    latest = ok(query(api_client, owner, dataset_id, plan))
    pinned = ok(query(api_client, owner, dataset_id, plan, version_id=v1))

    assert (latest["rows"], latest["execution"]["version_number"]) == ([[2]], 2)
    assert (pinned["rows"], pinned["execution"]["version_number"]) == ([[5010]], 1)


def test_schema_invalid_plan_is_a_structured_422(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")

    response = query(
        api_client,
        owner,
        sales,
        {"aggregations": [{"function": "sum", "column": "product_category", "alias": "x"}]},
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "INVALID_ANALYSIS_PLAN"
    assert error["details"] == [
        {
            "path": "aggregations[0].function",
            "code": "type_mismatch",
            "message": error["details"][0]["message"],
        }
    ]


@pytest.mark.parametrize(
    "plan",
    [
        {"sql": "DROP TABLE users"},
        {
            "select": ["order_id"],
            "filters": [{"column": "order_id", "op": "; DROP TABLE users", "value": 1}],
        },
        {
            "aggregations": [
                {"function": "read_csv('/etc/passwd')", "column": "revenue", "alias": "x"}
            ]
        },
        {"select": ['revenue" FROM users; --'], "limit": 1},
    ],
)
def test_injection_attempts_are_rejected_and_nothing_is_touched(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, plan: dict[str, Any]
) -> None:
    sales = upload_sample("sales.csv")

    response = query(api_client, owner, sales, plan)

    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"VALIDATION_ERROR", "INVALID_ANALYSIS_PLAN"}
    # The users table and the dataset are intact.
    assert api_client.get("/api/v1/auth/me", headers=owner).status_code == 200
    assert api_client.get(f"{DATASETS}/{sales}", headers=owner).status_code == 200


def test_injection_through_values_is_inert(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "filters": [{"column": "region", "op": "eq", "value": "North' OR '1'='1"}],
                "aggregations": [{"function": "count", "alias": "n"}],
            },
        )
    )

    assert body["rows"] == [[0]]  # compared literally: no region has that name


def test_missing_dataset_and_version(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")
    plan = {"aggregations": [{"function": "count", "alias": "n"}]}

    missing_dataset = query(api_client, owner, str(uuid.uuid4()), plan)
    missing_version = query(api_client, owner, sales, plan, version_id=str(uuid.uuid4()))

    assert missing_dataset.status_code == 404
    assert missing_dataset.json()["error"]["code"] == "DATASET_NOT_FOUND"
    assert missing_version.status_code == 404
    assert missing_version.json()["error"]["code"] == "DATASET_VERSION_NOT_FOUND"


def test_other_users_dataset_cannot_be_queried(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")
    version = api_client.get(f"{DATASETS}/{sales}", headers=owner).json()["versions"][0]["id"]
    intruder = register_and_login(api_client, "intruder@example.com")
    plan = {"aggregations": [{"function": "sum", "column": "revenue", "alias": "x"}]}

    by_latest = query(api_client, intruder, sales, plan)
    by_version = query(api_client, intruder, sales, plan, version_id=version)

    assert by_latest.status_code == by_version.status_code == 404
    assert "rows" not in by_latest.text


def test_query_requires_authentication(api_client: TestClient, upload_sample: Any) -> None:
    sales = upload_sample("sales.csv")

    response = api_client.post(f"{DATASETS}/{sales}/query", json={"plan": {}})

    assert response.status_code == 401


def test_missing_parquet_object_is_a_data_error(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, storage: S3ObjectStorage
) -> None:
    sales = upload_sample("sales.csv")
    storage.delete_prefix(f"datasets/{sales}/")

    response = query(
        api_client, owner, sales, {"aggregations": [{"function": "count", "alias": "n"}]}
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "DATASET_DATA_UNAVAILABLE"


def test_response_is_auditable_and_logs_hold_no_values(
    api_client: TestClient,
    owner: dict[str, str],
    upload_sample: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sales = upload_sample("sales.csv")
    secret = "Sensitive-Filter-Value-42"

    with caplog.at_level(logging.INFO):
        body = ok(
            query(
                api_client,
                owner,
                sales,
                {
                    "filters": [{"column": "region", "op": "eq", "value": secret}],
                    "aggregations": [{"function": "count", "alias": "n"}],
                },
            )
        )

    assert body["query"]["sql"].startswith('SELECT count(*) AS "n" FROM "dataset"')
    assert body["query"]["parameters"]["p1"] == secret  # returned to its owner, for audit
    executed = [r for r in caplog.records if r.getMessage() == "analysis_executed"]
    assert len(executed) == 1
    assert executed[0].__dict__["mode"] == "aggregate"
    server_logs = "\n".join(
        f"{r.getMessage()} {r.__dict__}" for r in caplog.records if r.name.startswith("app.")
    )
    assert secret not in server_logs
    assert "North" not in server_logs


# --- measures and correlation through the engine endpoint ----------------------------------------


def test_growth_per_region_through_the_engine_endpoint(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any, sample_data_dir: Path
) -> None:
    sales = upload_sample("sales.csv")
    by_region: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for row in _csv_rows(sample_data_dir / "sales.csv"):
        if row["region"]:
            by_region[row["region"]][row["order_date"][:4]] += float(row["revenue"])

    def year(value: int) -> dict[str, Any]:
        return {
            "column": "order_date",
            "op": "between",
            "low": f"{value}-01-01",
            "high": f"{value}-12-31",
        }

    body = ok(
        query(
            api_client,
            owner,
            sales,
            {
                "filters": [{"column": "region", "op": "is_not_null"}],
                "group_by": [{"column": "region"}],
                "aggregations": [
                    {
                        "function": "sum",
                        "column": "revenue",
                        "alias": "r24",
                        "filters": [year(2024)],
                    },
                    {
                        "function": "sum",
                        "column": "revenue",
                        "alias": "r25",
                        "filters": [year(2025)],
                    },
                ],
                "measures": [
                    {"kind": "percent_change", "alias": "growth", "value": "r25", "baseline": "r24"}
                ],
                "order_by": [{"field": "growth", "direction": "desc"}],
            },
        )
    )

    growth = {r[0]: r[3] for r in body["rows"]}
    assert growth == pytest.approx(
        {k: (v["2025"] - v["2024"]) / abs(v["2024"]) * 100 for k, v in by_region.items()}
    )
    assert [c["unit"] for c in body["columns"]] == [None, None, None, "percent"]
    assert "FILTER (WHERE" in body["query"]["sql"]


def test_invalid_measures_are_rejected_by_the_engine_endpoint(
    api_client: TestClient, owner: dict[str, str], upload_sample: Any
) -> None:
    sales = upload_sample("sales.csv")

    response = query(
        api_client,
        owner,
        sales,
        {
            "aggregations": [{"function": "avg", "column": "revenue", "alias": "avg_revenue"}],
            "measures": [{"kind": "share_of_total", "alias": "share", "of": "avg_revenue"}],
        },
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "INVALID_ANALYSIS_PLAN"
    assert [(i["path"], i["code"]) for i in error["details"]] == [
        ("measures[0].kind", "invalid_measure")
    ]
