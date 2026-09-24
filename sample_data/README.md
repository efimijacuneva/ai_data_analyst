# Sample data

Realistic, synthetic datasets generated deterministically by `scripts/generate_sample_data.py`
(Phase 3). They contain no real personal data.

| File | Shape (planned) | Demonstrates |
|---|---|---|
| `sales.csv` | ~5,000 orders, 2024–2025: order_id, order_date, customer_id, region, product_category, product, quantity, unit_price, discount, revenue | aggregation, grouping, filtering, time series, comparison |
| `customers.csv` | ~1,000 customers: customer_id, signup_date, region, segment, age_band | joins by concept, grouping, "most customers" questions |
| `churn.csv` | ~3,000 subscribers: tenure, plan, monthly_charges, support_tickets, …, `churned` | binary classification with MLflow |

Deliberate data-quality issues, used to exercise profiling: some missing values, a few
duplicate rows, and one likely-ID column per file.

## Example questions

| Question | Dataset | Path |
|---|---|---|
| Which product category generated the highest revenue? | sales | analysis (grouping) |
| What was the monthly revenue trend? / Show monthly revenue trends. | sales | analysis (time series) + chart |
| What is the average order value? | sales | analysis (aggregation) |
| Compare revenue between 2024 and 2025. | sales | analysis (comparison) |
| How much revenue came from the North region? | sales | analysis (filtering) |
| Which region has the most customers? | customers | analysis (grouping) |
| How many missing values does each column have? | any | profiling |
| Predict customer churn. | churn | ML (classification) |
