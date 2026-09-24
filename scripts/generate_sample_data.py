"""Generate the deterministic, synthetic demo datasets in sample_data/.

Standard library only (Python 3.10+). The same seed always produces byte-identical
files. No real personal data is involved.

    python scripts/generate_sample_data.py
"""

import csv
import datetime as dt
import math
import random
from pathlib import Path

SEED = 42
OUT = Path(__file__).resolve().parent.parent / "sample_data"

REGIONS = ["North", "South", "East", "West", "Central"]
REGION_WEIGHTS = [0.28, 0.22, 0.2, 0.18, 0.12]
CATALOGUE = {
    "Electronics": {"Headphones": 79.0, "Smartwatch": 199.0, "Charger": 24.0},
    "Books": {"Novel": 14.0, "Cookbook": 28.0, "Textbook": 65.0},
    "Clothing": {"T-Shirt": 18.0, "Jacket": 95.0, "Sneakers": 110.0},
    "Home": {"Lamp": 45.0, "Cushion": 22.0, "Kettle": 39.0},
    "Toys": {"Puzzle": 19.0, "Board Game": 35.0, "Robot Kit": 89.0},
    "Sports": {"Yoga Mat": 29.0, "Dumbbells": 55.0, "Tennis Racket": 120.0},
}
SEGMENTS = ["Consumer", "Corporate", "Small Business"]
AGE_BANDS = ["18-24", "25-34", "35-44", "45-54", "55-64", "65+"]


def _write(name: str, header: list[str], rows: list[list[object]]) -> None:
    path = OUT / name
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
    print(f"wrote {path.relative_to(OUT.parent)} ({len(rows)} rows)")


def customers(rng: random.Random, count: int = 1000) -> list[list[object]]:
    start = dt.date(2021, 1, 1)
    rows: list[list[object]] = []
    for i in range(1, count + 1):
        signup = start + dt.timedelta(days=rng.randrange(0, 4 * 365))
        rows.append(
            [
                f"C{i:04d}",
                signup.isoformat(),
                rng.choices(REGIONS, REGION_WEIGHTS)[0],
                rng.choices(SEGMENTS, [0.6, 0.25, 0.15])[0],
                "" if rng.random() < 0.03 else rng.choice(AGE_BANDS),  # ~3% missing
            ]
        )
    return rows


def sales(rng: random.Random, count: int = 5000) -> list[list[object]]:
    start = dt.date(2024, 1, 1)
    days = (dt.date(2025, 12, 31) - start).days + 1
    rows: list[list[object]] = []
    order_id = 100000
    while len(rows) < count:
        day = start + dt.timedelta(days=rng.randrange(days))
        # Seasonality (Nov/Dec peak) and ~15% growth in 2025, via rejection sampling.
        weight = (1.6 if day.month in (11, 12) else 1.0) * (1.15 if day.year == 2025 else 1.0)
        if rng.random() > weight / (1.6 * 1.15):
            continue
        category = rng.choices(list(CATALOGUE), [0.25, 0.15, 0.2, 0.15, 0.1, 0.15])[0]
        product = rng.choice(list(CATALOGUE[category]))
        unit_price = round(CATALOGUE[category][product] * rng.uniform(0.9, 1.1), 2)
        quantity = rng.choices([1, 2, 3, 4, 5], [0.5, 0.25, 0.12, 0.08, 0.05])[0]
        discount = rng.choices([0.0, 0.05, 0.1, 0.2], [0.6, 0.2, 0.15, 0.05])[0]
        order_id += 1
        rows.append(
            [
                order_id,
                day.isoformat(),
                f"C{rng.randint(1, 1000):04d}",
                "" if rng.random() < 0.01 else rng.choices(REGIONS, REGION_WEIGHTS)[0],
                category,
                product,
                quantity,
                unit_price,
                "" if rng.random() < 0.005 else discount,
                round(quantity * unit_price * (1 - discount), 2),
            ]
        )
    rows.sort(key=lambda r: (str(r[1]), int(str(r[0]))))
    rows.extend(rng.sample(rows, 10))  # deliberate exact duplicate rows
    return rows


def churn(rng: random.Random, count: int = 3000) -> list[list[object]]:
    plans = {"Basic": 29.0, "Standard": 59.0, "Premium": 99.0}
    contracts = ["Month-to-month", "One year", "Two year"]
    payments = ["Card", "Bank transfer", "PayPal", "Invoice"]
    rows: list[list[object]] = []
    for i in range(1, count + 1):
        plan = rng.choices(list(plans), [0.45, 0.35, 0.2])[0]
        contract = rng.choices(contracts, [0.55, 0.25, 0.2])[0]
        tenure = rng.randint(0, 72)
        monthly = round(plans[plan] * rng.uniform(0.85, 1.25), 2)
        tickets = min(int(rng.expovariate(0.7)), 12)
        streaming = rng.random() < 0.4
        # Known ground truth: churn rises with tickets and month-to-month contracts,
        # and falls with tenure and longer contracts.
        logit = (
            -1.2
            + 0.45 * tickets
            - 0.045 * tenure
            + {"Month-to-month": 1.1, "One year": -0.3, "Two year": -1.4}[contract]
            + 0.008 * (monthly - 50)
            + (-0.3 if streaming else 0.0)
        )
        churned = rng.random() < 1 / (1 + math.exp(-logit))
        total = "" if tenure == 0 else round(monthly * tenure * rng.uniform(0.97, 1.0), 2)
        rows.append(
            [
                f"S{i:05d}",
                tenure,
                plan,
                contract,
                rng.choice(payments),
                monthly,
                total,
                tickets,
                "Yes" if streaming else "No",
                "Yes" if churned else "No",
            ]
        )
    return rows


def main() -> None:
    rng = random.Random(SEED)
    OUT.mkdir(exist_ok=True)
    _write(
        "customers.csv",
        ["customer_id", "signup_date", "region", "segment", "age_band"],
        customers(rng),
    )
    _write(
        "sales.csv",
        [
            "order_id", "order_date", "customer_id", "region", "product_category",
            "product", "quantity", "unit_price", "discount", "revenue",
        ],
        sales(rng),
    )  # fmt: skip
    _write(
        "churn.csv",
        [
            "subscriber_id", "tenure_months", "plan", "contract", "payment_method",
            "monthly_charges", "total_charges", "support_tickets", "has_streaming", "churned",
        ],
        churn(rng),
    )  # fmt: skip


if __name__ == "__main__":
    main()
