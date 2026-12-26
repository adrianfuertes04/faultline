# Checkout incident fixture

This small dbt project deliberately contains a silent accounting bug. All orders and payments are synthetic. Integer amounts are in cents.

| Channel | Expected bookings | Reported bookings | Net payments |
| --- | ---: | ---: | ---: |
| web | 24,000 | 36,000 | 24,000 |
| store | 12,000 | 19,000 | 9,500 |
| mobile | 11,500 | 11,500 | 8,000 |
| **Total** | **47,500** | **66,500** | **41,500** |

Two equal web orders rule out summing distinct amounts. One order has two installments, one has a refund and one is unpaid. The reporting grain is one row per channel.

## Reproduce the incident

From the repository root in an activated Python 3.12 virtual environment, run

```sh
python -m pip install -r requirements-dbt.txt
cd warehouse
dbt build --profiles-dir .
```

Expect one failing test, `bookings_reconcile`, with two affected channels. The eight remaining tests pass. Inspect `target/run_results.json` for test statuses and `target/manifest.json` for upstream models. The fixture uses a local DuckDB file.
