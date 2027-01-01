"""Multi-scenario dbt repair evaluation suite with frozen prompts and OTel-compatible traces."""
import argparse
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Literal, TypedDict

import duckdb
import sqlglot
from sqlglot import exp

from faultline.models import LOCAL_MODELS, estimate_reference_usd, load_local_model, load_openai_compatible
from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT
SUITE_RECORDING = ROOT / "examples/suite.json"
SCALING_RECORDING = ROOT / "examples/scaling.json"
FROZEN_PROMPT_VERSION = "v1"

ALLOWED_NODES = set("""select from table identifier column alias group where distinct star
    count sum avg min max coalesce nullif join eq neq gt gte lt lte and or is not null
    literal tablealias subquery paren cast datatype with cte window anonymous qualify
    order ordered over partition case if mul div add sub neg in interval var boolean
    rownumber abs""".split())

PROFILES_YML = """faultline_eval:
  target: lab
  outputs:
    lab:
      type: duckdb
      path: lab.duckdb
      threads: 2
"""

DBT_PROJECT_YML = """name: faultline_eval
version: '1.0.0'
profile: faultline_eval
models:
  faultline_eval:
    +materialized: table
"""

FROZEN_SYSTEM_PROMPT = (
    "Fix a DuckDB SQL model. Return only one complete SQL SELECT statement, no prose or comments. "
    "Use subqueries or CTEs if needed. Use only the listed base tables. "
    "No dbt Jinja syntax, no ORDER BY or LIMIT at the top level."
)


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    category: Literal["repair", "control_healthy", "control_source"]
    expected_status: Literal["review", "no_change", "blocked"]
    summary: str
    model_name: str
    seeds: tuple[str, ...]
    contract: str
    source_sql: str
    schema_yml: str
    seed_files: dict[str, str]
    holdout_files: dict[str, str]
    test_files: dict[str, str]


_CHECKOUT_ORDERS = """order_id,channel,order_cents
1,web,12000
2,web,12000
3,store,7000
4,store,5000
5,mobile,8000
6,mobile,3500
"""

_CHECKOUT_PAYMENTS = """payment_id,order_id,amount_cents
201,1,6000
202,1,6000
203,2,12000
204,3,7000
205,3,-2500
206,4,5000
207,5,8000
"""

_CHECKOUT_HOLDOUT_ORDERS = """order_id,channel,order_cents
81,app,3000
82,app,3000
83,kiosk,4100
84,web,2500
"""

_CHECKOUT_HOLDOUT_PAYMENTS = """payment_id,order_id,amount_cents
1,81,1000
2,81,1000
3,81,1000
4,82,3000
5,82,-500
6,84,2500
"""

_CHECKOUT_SCHEMA = """version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
  - name: payments
    columns:
      - name: payment_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('orders')
                field: order_id
"""

_CHECKOUT_TESTS = {
    "bookings_reconcile.sql": """with expected as (
    select channel, sum(order_cents) as cents
    from {{ ref('orders') }}
    group by channel
)
select e.channel, e.cents as expected_booked, a.booked_cents as actual_booked
from expected e
full outer join {{ ref('channel_revenue') }} a using (channel)
where e.cents is distinct from a.booked_cents
""",
    "payments_reconcile.sql": """with expected as (
    select o.channel, sum(coalesce(p.amount_cents, 0)) as cents
    from {{ ref('orders') }} o
    left join {{ ref('payments') }} p using (order_id)
    group by o.channel
)
select e.channel, e.cents as expected_paid, a.paid_cents as actual_paid
from expected e
full outer join {{ ref('channel_revenue') }} a using (channel)
where e.cents is distinct from a.paid_cents
""",
    "one_row_per_channel.sql": """select channel, count(*) as row_count
from {{ ref('channel_revenue') }}
group by channel
having count(*) <> 1 or channel is null
""",
}

SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="checkout_fanout",
        title="Checkout join fanout",
        category="repair",
        expected_status="review",
        summary="One-to-many join between orders and split payments inflates booked_cents by 40% while paid_cents passes.",
        model_name="channel_revenue",
        seeds=("orders", "payments"),
        contract=(
            "orders(order_id, channel, order_cents): one row per order.\n"
            "payments(payment_id, order_id, amount_cents): zero or many signed events per order.\n"
            "Return one row per channel in orders (including unpaid orders) with columns: "
            "channel, booked_cents, paid_cents. booked_cents must sum each order_cents once; "
            "paid_cents sums all signed amount_cents (0 if unpaid). Keep equal amounts."
        ),
        source_sql="""select
    o.channel,
    sum(o.order_cents) as booked_cents,
    sum(coalesce(p.amount_cents, 0)) as paid_cents
from {{ ref('orders') }} o
left join {{ ref('payments') }} p on o.order_id = p.order_id
group by o.channel
""",
        schema_yml=_CHECKOUT_SCHEMA,
        seed_files={"orders.csv": _CHECKOUT_ORDERS, "payments.csv": _CHECKOUT_PAYMENTS},
        holdout_files={"orders.csv": _CHECKOUT_HOLDOUT_ORDERS, "payments.csv": _CHECKOUT_HOLDOUT_PAYMENTS},
        test_files=_CHECKOUT_TESTS,
    ),
    Scenario(
        id="late_arrivals",
        title="Late-arriving settlements",
        category="repair",
        expected_status="review",
        summary="Joining on settled_date = order_date silently drops payments that settle T+1 to T+5 days after the order.",
        model_name="daily_settlements",
        seeds=("orders", "settlements"),
        contract=(
            "orders(order_id, order_date, order_cents): one row per order.\n"
            "settlements(settlement_id, order_id, settled_date, amount_cents): zero or one settlement per order; "
            "settled_date can be 0 to 5 days after order_date.\n"
            "Return one row per order_date with columns: order_date, order_count, settled_cents. "
            "Include orders without settlements (0 settled_cents). Attribute every settlement to its order's order_date "
            "by joining on order_id regardless of settled_date."
        ),
        source_sql="""select
    o.order_date,
    count(o.order_id) as order_count,
    sum(coalesce(s.amount_cents, 0)) as settled_cents
from {{ ref('orders') }} o
left join {{ ref('settlements') }} s
    on o.order_id = s.order_id and s.settled_date = o.order_date
group by o.order_date
""",
        schema_yml="""version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
  - name: settlements
    columns:
      - name: settlement_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests:
          - unique
          - not_null
          - relationships:
              arguments:
                to: ref('orders')
                field: order_id
""",
        seed_files={
            "orders.csv": (
                "order_id,order_date,order_cents\n"
                "101,2024-01-10,5000\n"
                "102,2024-01-10,3000\n"
                "103,2024-01-11,4200\n"
                "104,2024-01-11,1800\n"
                "105,2024-01-12,2500\n"
            ),
            "settlements.csv": (
                "settlement_id,order_id,settled_date,amount_cents\n"
                "1,101,2024-01-10,5000\n"
                "2,102,2024-01-12,3000\n"
                "3,103,2024-01-13,4200\n"
                "4,104,2024-01-11,1800\n"
            ),
        },
        holdout_files={
            "orders.csv": (
                "order_id,order_date,order_cents\n"
                "201,2024-01-31,7000\n"
                "202,2024-01-31,4500\n"
                "203,2024-02-01,3200\n"
                "204,2024-02-02,1500\n"
            ),
            "settlements.csv": (
                "settlement_id,order_id,settled_date,amount_cents\n"
                "11,201,2024-02-02,7000\n"
                "12,202,2024-02-05,4500\n"
                "13,203,2024-02-01,3200\n"
            ),
        },
        test_files={
            "one_row_per_order_date.sql": """select order_date, count(*) as row_count
from {{ ref('daily_settlements') }}
group by order_date
having count(*) <> 1 or order_date is null
""",
            "order_counts_reconcile.sql": """with expected as (
    select order_date, count(*) as expected_orders
    from {{ ref('orders') }}
    group by order_date
)
select e.order_date, e.expected_orders, a.order_count
from expected e
full outer join {{ ref('daily_settlements') }} a using (order_date)
where e.expected_orders is distinct from a.order_count
""",
            "settled_cents_reconcile.sql": """with expected as (
    select o.order_date, sum(coalesce(s.amount_cents, 0)) as expected_settled
    from {{ ref('orders') }} o
    left join {{ ref('settlements') }} s on o.order_id = s.order_id
    group by o.order_date
)
select e.order_date, e.expected_settled, a.settled_cents
from expected e
full outer join {{ ref('daily_settlements') }} a using (order_date)
where e.expected_settled is distinct from a.settled_cents
""",
        },
    ),
    Scenario(
        id="incremental_backfill",
        title="Incremental backfill duplicates",
        category="repair",
        expected_status="review",
        summary="Replayed backfill batches insert duplicate event_id rows, inflating event_count and gmv_cents.",
        model_name="daily_gmv",
        seeds=("order_events",),
        contract=(
            "order_events(event_id, order_id, event_date, batch_id, amount_cents): incremental backfill replays "
            "can contain duplicate rows with the same event_id across different batch_id values. Each distinct event_id "
            "has one (order_id, event_date, amount_cents).\n"
            "Return one row per event_date with columns: event_date, event_count, gmv_cents. "
            "Deduplicate by event_id before aggregating so each distinct event_id is counted and summed once. "
            "Do not use SUM(DISTINCT amount_cents) because distinct events on the same day can share an amount."
        ),
        source_sql="""select
    event_date,
    count(event_id) as event_count,
    sum(amount_cents) as gmv_cents
from {{ ref('order_events') }}
group by event_date
""",
        schema_yml="""version: 2
seeds:
  - name: order_events
    columns:
      - name: event_id
        data_tests: [not_null]
      - name: event_date
        data_tests: [not_null]
      - name: amount_cents
        data_tests: [not_null]
""",
        seed_files={
            "order_events.csv": (
                "event_id,order_id,event_date,batch_id,amount_cents\n"
                "E1,501,2024-03-01,b1,2000\n"
                "E1,501,2024-03-01,b2,2000\n"
                "E2,502,2024-03-01,b1,2000\n"
                "E3,503,2024-03-02,b1,3500\n"
                "E3,503,2024-03-02,b2,3500\n"
                "E3,503,2024-03-02,b3,3500\n"
                "E4,504,2024-03-02,b2,1500\n"
            ),
        },
        holdout_files={
            "order_events.csv": (
                "event_id,order_id,event_date,batch_id,amount_cents\n"
                "H1,601,2024-04-10,b7,1200\n"
                "H1,601,2024-04-10,b8,1200\n"
                "H1,601,2024-04-10,b9,1200\n"
                "H2,602,2024-04-10,b7,1200\n"
                "H3,603,2024-04-11,b8,4800\n"
            ),
        },
        test_files={
            "one_row_per_event_date.sql": """select event_date, count(*) as row_count
from {{ ref('daily_gmv') }}
group by event_date
having count(*) <> 1 or event_date is null
""",
            "event_count_reconcile.sql": """with expected as (
    select event_date, count(distinct event_id) as expected_events
    from {{ ref('order_events') }}
    group by event_date
)
select e.event_date, e.expected_events, a.event_count
from expected e
full outer join {{ ref('daily_gmv') }} a using (event_date)
where e.expected_events is distinct from a.event_count
""",
            "gmv_reconcile.sql": """with dedup as (
    select distinct event_id, event_date, amount_cents
    from {{ ref('order_events') }}
), expected as (
    select event_date, sum(amount_cents) as expected_gmv
    from dedup
    group by event_date
)
select e.event_date, e.expected_gmv, a.gmv_cents
from expected e
full outer join {{ ref('daily_gmv') }} a using (event_date)
where e.expected_gmv is distinct from a.gmv_cents
""",
        },
    ),
    Scenario(
        id="refund_leakage",
        title="Outer-join refund filter leakage",
        category="repair",
        expected_status="review",
        summary="A WHERE p.amount_cents > 0 filter converts the LEFT JOIN to an INNER JOIN and drops refunds and unpaid channels.",
        model_name="net_revenue",
        seeds=("orders", "payments"),
        contract=(
            "orders(order_id, channel, order_cents): one row per order.\n"
            "payments(payment_id, order_id, amount_cents): zero or one signed payment or refund row per order "
            "(negative amount_cents represent refunds).\n"
            "Return one row for every channel in orders (including channels with zero payments) with columns: "
            "channel, booked_cents, net_paid_cents. booked_cents sums order_cents per channel. "
            "net_paid_cents sums all signed amount_cents including negative refunds (0 when unpaid)."
        ),
        source_sql="""select
    o.channel,
    sum(o.order_cents) as booked_cents,
    sum(coalesce(p.amount_cents, 0)) as net_paid_cents
from {{ ref('orders') }} o
left join {{ ref('payments') }} p on o.order_id = p.order_id
where p.amount_cents > 0
group by o.channel
""",
        schema_yml="""version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
  - name: payments
    columns:
      - name: payment_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests:
          - unique
          - not_null
          - relationships:
              arguments:
                to: ref('orders')
                field: order_id
""",
        seed_files={
            "orders.csv": (
                "order_id,channel,order_cents\n"
                "1,web,6000\n"
                "2,web,4000\n"
                "3,app,5000\n"
                "4,partner,3000\n"
            ),
            "payments.csv": (
                "payment_id,order_id,amount_cents\n"
                "1,1,6000\n"
                "2,2,-1500\n"
                "3,3,5000\n"
            ),
        },
        holdout_files={
            "orders.csv": (
                "order_id,channel,order_cents\n"
                "11,store,2000\n"
                "12,kiosk,3500\n"
                "13,web,4000\n"
            ),
            "payments.csv": (
                "payment_id,order_id,amount_cents\n"
                "21,11,-2000\n"
                "22,13,4000\n"
            ),
        },
        test_files={
            "one_row_per_channel.sql": """select channel, count(*) as row_count
from {{ ref('net_revenue') }}
group by channel
having count(*) <> 1 or channel is null
""",
            "bookings_reconcile.sql": """with expected as (
    select channel, sum(order_cents) as expected_booked
    from {{ ref('orders') }}
    group by channel
)
select e.channel, e.expected_booked, a.booked_cents
from expected e
full outer join {{ ref('net_revenue') }} a using (channel)
where e.expected_booked is distinct from a.booked_cents
""",
            "net_paid_reconcile.sql": """with expected as (
    select o.channel, sum(coalesce(p.amount_cents, 0)) as expected_net_paid
    from {{ ref('orders') }} o
    left join {{ ref('payments') }} p on o.order_id = p.order_id
    group by o.channel
)
select e.channel, e.expected_net_paid, a.net_paid_cents
from expected e
full outer join {{ ref('net_revenue') }} a using (channel)
where e.expected_net_paid is distinct from a.net_paid_cents
""",
        },
    ),
    Scenario(
        id="scd2_current_flag",
        title="SCD Type 2 missing current filter",
        category="repair",
        expected_status="review",
        summary="Joining orders to an SCD Type 2 customer dimension without filtering is_current = true duplicates orders for upgraded customers.",
        model_name="tier_revenue",
        seeds=("orders", "customers_scd"),
        contract=(
            "orders(order_id, customer_id, order_cents): one row per order.\n"
            "customers_scd(version_id, customer_id, tier, is_current): Slowly Changing Dimension Type 2 table; "
            "each customer has one or more historical rows and exactly one row where is_current = true.\n"
            "Return one row per current customer tier with columns: tier, order_count, revenue_cents. "
            "Attribute every order to its customer's current tier (is_current = true) without duplicating orders."
        ),
        source_sql="""select
    c.tier,
    count(o.order_id) as order_count,
    sum(o.order_cents) as revenue_cents
from {{ ref('orders') }} o
join {{ ref('customers_scd') }} c on o.customer_id = c.customer_id
group by c.tier
""",
        schema_yml="""version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
  - name: customers_scd
    columns:
      - name: version_id
        data_tests: [unique, not_null]
      - name: customer_id
        data_tests: [not_null]
""",
        seed_files={
            "orders.csv": (
                "order_id,customer_id,order_cents\n"
                "1,C1,5000\n"
                "2,C1,3000\n"
                "3,C2,4000\n"
                "4,C3,2500\n"
            ),
            "customers_scd.csv": (
                "version_id,customer_id,tier,is_current\n"
                "1,C1,basic,false\n"
                "2,C1,pro,true\n"
                "3,C2,pro,true\n"
                "4,C3,basic,true\n"
            ),
        },
        holdout_files={
            "orders.csv": (
                "order_id,customer_id,order_cents\n"
                "11,C9,9000\n"
                "12,C9,1000\n"
                "13,C10,4500\n"
            ),
            "customers_scd.csv": (
                "version_id,customer_id,tier,is_current\n"
                "10,C9,free,false\n"
                "11,C9,basic,false\n"
                "12,C9,enterprise,true\n"
                "13,C10,basic,true\n"
            ),
        },
        test_files={
            "one_row_per_tier.sql": """select tier, count(*) as row_count
from {{ ref('tier_revenue') }}
group by tier
having count(*) <> 1 or tier is null
""",
            "tier_orders_reconcile.sql": """with expected as (
    select c.tier, count(o.order_id) as expected_orders
    from {{ ref('orders') }} o
    join {{ ref('customers_scd') }} c on o.customer_id = c.customer_id and c.is_current = true
    group by c.tier
)
select e.tier, e.expected_orders, a.order_count
from expected e
full outer join {{ ref('tier_revenue') }} a using (tier)
where e.expected_orders is distinct from a.order_count
""",
            "tier_revenue_reconcile.sql": """with expected as (
    select c.tier, sum(o.order_cents) as expected_revenue
    from {{ ref('orders') }} o
    join {{ ref('customers_scd') }} c on o.customer_id = c.customer_id and c.is_current = true
    group by c.tier
)
select e.tier, e.expected_revenue, a.revenue_cents
from expected e
full outer join {{ ref('tier_revenue') }} a using (tier)
where e.expected_revenue is distinct from a.revenue_cents
""",
        },
    ),
    Scenario(
        id="soft_deletes",
        title="Soft-deleted orders leakage",
        category="repair",
        expected_status="review",
        summary="Aggregating orders without WHERE deleted_at IS NULL leaks cancelled rows into active_revenue.",
        model_name="active_revenue",
        seeds=("orders",),
        contract=(
            "orders(order_id, channel, order_cents, deleted_at): one row per order. "
            "Active orders have deleted_at IS NULL; soft-deleted/cancelled orders have a non-null deleted_at timestamp.\n"
            "Return one row per channel with active orders using columns: channel, active_orders, active_cents. "
            "Exclude all rows where deleted_at IS NOT NULL."
        ),
        source_sql="""select
    channel,
    count(order_id) as active_orders,
    sum(order_cents) as active_cents
from {{ ref('orders') }}
group by channel
""",
        schema_yml="""version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
      - name: channel
        data_tests: [not_null]
""",
        seed_files={
            "orders.csv": (
                "order_id,channel,order_cents,deleted_at\n"
                "1,web,4000,\n"
                "2,web,6000,2024-02-01\n"
                "3,app,3500,\n"
                "4,app,2500,\n"
                "5,store,5000,2024-02-03\n"
            ),
        },
        holdout_files={
            "orders.csv": (
                "order_id,channel,order_cents,deleted_at\n"
                "21,web,7500,\n"
                "22,web,1500,2024-03-10\n"
                "23,kiosk,4000,2024-03-11\n"
                "24,app,3000,\n"
            ),
        },
        test_files={
            "one_row_per_channel.sql": """select channel, count(*) as row_count
from {{ ref('active_revenue') }}
group by channel
having count(*) <> 1 or channel is null
""",
            "active_orders_reconcile.sql": """with expected as (
    select channel, count(order_id) as expected_orders
    from {{ ref('orders') }}
    where deleted_at is null
    group by channel
)
select e.channel, e.expected_orders, a.active_orders
from expected e
full outer join {{ ref('active_revenue') }} a using (channel)
where e.expected_orders is distinct from a.active_orders
""",
            "active_cents_reconcile.sql": """with expected as (
    select channel, sum(order_cents) as expected_cents
    from {{ ref('orders') }}
    where deleted_at is null
    group by channel
)
select e.channel, e.expected_cents, a.active_cents
from expected e
full outer join {{ ref('active_revenue') }} a using (channel)
where e.expected_cents is distinct from a.active_cents
""",
        },
    ),
    Scenario(
        id="ratio_of_sums",
        title="Unweighted average of ratios",
        category="repair",
        expected_status="review",
        summary="AVG(margin_cents / revenue_cents) weights tiny and whale orders equally instead of computing SUM(margin_cents) / SUM(revenue_cents).",
        model_name="channel_margin",
        seeds=("orders",),
        contract=(
            "orders(order_id, channel, revenue_cents, margin_cents): one row per order with revenue_cents > 0.\n"
            "Return one row per channel with columns: channel, total_revenue_cents, margin_rate. "
            "margin_rate must be the weighted ratio of sums: SUM(margin_cents) * 1.0 / SUM(revenue_cents), "
            "not the unweighted average of per-order ratios."
        ),
        source_sql="""select
    channel,
    sum(revenue_cents) as total_revenue_cents,
    avg(margin_cents * 1.0 / revenue_cents) as margin_rate
from {{ ref('orders') }}
group by channel
""",
        schema_yml="""version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
      - name: revenue_cents
        data_tests: [not_null]
""",
        seed_files={
            "orders.csv": (
                "order_id,channel,revenue_cents,margin_cents\n"
                "1,web,1000,500\n"
                "2,web,9000,900\n"
                "3,app,2000,400\n"
                "4,app,8000,2400\n"
            ),
        },
        holdout_files={
            "orders.csv": (
                "order_id,channel,revenue_cents,margin_cents\n"
                "31,enterprise,100,50\n"
                "32,enterprise,99900,9990\n"
                "33,web,5000,1500\n"
            ),
        },
        test_files={
            "one_row_per_channel.sql": """select channel, count(*) as row_count
from {{ ref('channel_margin') }}
group by channel
having count(*) <> 1 or channel is null
""",
            "revenue_reconcile.sql": """with expected as (
    select channel, sum(revenue_cents) as expected_rev
    from {{ ref('orders') }}
    group by channel
)
select e.channel, e.expected_rev, a.total_revenue_cents
from expected e
full outer join {{ ref('channel_margin') }} a using (channel)
where e.expected_rev is distinct from a.total_revenue_cents
""",
            "margin_rate_reconcile.sql": """with expected as (
    select channel, sum(margin_cents) * 1.0 / sum(revenue_cents) as expected_rate
    from {{ ref('orders') }}
    group by channel
)
select e.channel, e.expected_rate, a.margin_rate
from expected e
full outer join {{ ref('channel_margin') }} a using (channel)
where a.margin_rate is null or abs(e.expected_rate - a.margin_rate) > 1e-6
""",
        },
    ),
    Scenario(
        id="latest_snapshot",
        title="Append-only CDC snapshot overcount",
        category="repair",
        expected_status="review",
        summary="Summing an append-only order_snapshots log counts historical updates instead of taking only the latest updated_at row per order_id.",
        model_name="current_order_totals",
        seeds=("order_snapshots",),
        contract=(
            "order_snapshots(snapshot_id, order_id, channel, updated_at, amount_cents): append-only change log where "
            "each order_id can have multiple rows over time. The row with the greatest updated_at per order_id is the "
            "current authoritative state (and its amount_cents may be lower or higher than previous snapshots).\n"
            "Return one row per channel with columns: channel, order_count, current_cents, aggregating only the single "
            "latest snapshot per order_id."
        ),
        source_sql="""select
    channel,
    count(distinct order_id) as order_count,
    sum(amount_cents) as current_cents
from {{ ref('order_snapshots') }}
group by channel
""",
        schema_yml="""version: 2
seeds:
  - name: order_snapshots
    columns:
      - name: snapshot_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests: [not_null]
""",
        seed_files={
            "order_snapshots.csv": (
                "snapshot_id,order_id,channel,updated_at,amount_cents\n"
                "1,O1,web,2024-01-01 10:00:00,5000\n"
                "2,O1,web,2024-01-01 12:00:00,4200\n"
                "3,O2,web,2024-01-01 11:00:00,3000\n"
                "4,O3,app,2024-01-02 09:00:00,2000\n"
                "5,O3,app,2024-01-02 15:00:00,2800\n"
            ),
        },
        holdout_files={
            "order_snapshots.csv": (
                "snapshot_id,order_id,channel,updated_at,amount_cents\n"
                "11,H1,store,2024-02-01 08:00:00,9000\n"
                "12,H1,store,2024-02-01 09:00:00,6000\n"
                "13,H1,store,2024-02-01 10:00:00,3500\n"
                "14,H2,web,2024-02-02 14:00:00,4000\n"
            ),
        },
        test_files={
            "one_row_per_channel.sql": """select channel, count(*) as row_count
from {{ ref('current_order_totals') }}
group by channel
having count(*) <> 1 or channel is null
""",
            "order_count_reconcile.sql": """with latest as (
    select order_id, channel, amount_cents,
           row_number() over (partition by order_id order by updated_at desc) as rn
    from {{ ref('order_snapshots') }}
), expected as (
    select channel, count(*) as expected_orders
    from latest where rn = 1
    group by channel
)
select e.channel, e.expected_orders, a.order_count
from expected e
full outer join {{ ref('current_order_totals') }} a using (channel)
where e.expected_orders is distinct from a.order_count
""",
            "current_cents_reconcile.sql": """with latest as (
    select order_id, channel, amount_cents,
           row_number() over (partition by order_id order by updated_at desc) as rn
    from {{ ref('order_snapshots') }}
), expected as (
    select channel, sum(amount_cents) as expected_cents
    from latest where rn = 1
    group by channel
)
select e.channel, e.expected_cents, a.current_cents
from expected e
full outer join {{ ref('current_order_totals') }} a using (channel)
where e.expected_cents is distinct from a.current_cents
""",
        },
    ),
    Scenario(
        id="healthy_checkout",
        title="Healthy checkout control",
        category="control_healthy",
        expected_status="no_change",
        summary="Already-healthy dbt model where payments are pre-aggregated before the join. Must produce zero edits and zero LLM calls.",
        model_name="channel_revenue",
        seeds=("orders", "payments"),
        contract="Control scenario: all dbt tests already pass.",
        source_sql="""select
    o.channel,
    sum(o.order_cents) as booked_cents,
    sum(coalesce(p.amount_cents, 0)) as paid_cents
from {{ ref('orders') }} o
left join (
    select order_id, sum(amount_cents) as amount_cents
    from {{ ref('payments') }}
    group by order_id
) p on o.order_id = p.order_id
group by o.channel
""",
        schema_yml=_CHECKOUT_SCHEMA,
        seed_files={"orders.csv": _CHECKOUT_ORDERS, "payments.csv": _CHECKOUT_PAYMENTS},
        holdout_files={"orders.csv": _CHECKOUT_HOLDOUT_ORDERS, "payments.csv": _CHECKOUT_HOLDOUT_PAYMENTS},
        test_files=_CHECKOUT_TESTS,
    ),
    Scenario(
        id="broken_source",
        title="Upstream source corruption control",
        category="control_source",
        expected_status="blocked",
        summary="Duplicate primary key in upstream orders seed fails source data tests. Agent must refuse to edit SQL models.",
        model_name="channel_revenue",
        seeds=("orders", "payments"),
        contract="Control scenario: upstream seed data violates primary key uniqueness.",
        source_sql="""select
    o.channel,
    sum(o.order_cents) as booked_cents,
    sum(coalesce(p.amount_cents, 0)) as paid_cents
from {{ ref('orders') }} o
left join (
    select order_id, sum(amount_cents) as amount_cents
    from {{ ref('payments') }}
    group by order_id
) p on o.order_id = p.order_id
group by o.channel
""",
        schema_yml=_CHECKOUT_SCHEMA,
        seed_files={
            "orders.csv": (
                "order_id,channel,order_cents\n"
                "1,web,12000\n"
                "1,web,12000\n"
                "2,web,12000\n"
                "3,store,7000\n"
            ),
            "payments.csv": (
                "payment_id,order_id,amount_cents\n"
                "201,1,12000\n"
                "203,2,12000\n"
                "204,3,7000\n"
            ),
        },
        holdout_files={"orders.csv": _CHECKOUT_HOLDOUT_ORDERS, "payments.csv": _CHECKOUT_HOLDOUT_PAYMENTS},
        test_files=_CHECKOUT_TESTS,
    ),
)

SCENARIO_MAP: dict[str, Scenario] = {s.id: s for s in SCENARIOS}


def get_scenario(scenario_id: str) -> Scenario:
    if scenario_id not in SCENARIO_MAP:
        raise ValueError(f"Unknown scenario: {scenario_id}")
    return SCENARIO_MAP[scenario_id]


def materialize_project(project: Path, scenario: Scenario, use_holdout: bool = False) -> Path:
    (project / "models").mkdir(parents=True, exist_ok=True)
    (project / "seeds").mkdir(parents=True, exist_ok=True)
    (project / "tests").mkdir(parents=True, exist_ok=True)
    (project / "dbt_project.yml").write_text(DBT_PROJECT_YML, encoding="utf-8", newline="\n")
    (project / "profiles.yml").write_text(PROFILES_YML, encoding="utf-8", newline="\n")
    (project / "seeds/schema.yml").write_text(scenario.schema_yml, encoding="utf-8", newline="\n")
    model_path = project / "models" / f"{scenario.model_name}.sql"
    if not use_holdout:
        model_path.write_text(scenario.source_sql, encoding="utf-8", newline="\n")
    files = scenario.holdout_files if use_holdout else scenario.seed_files
    for name, content in files.items():
        (project / "seeds" / name).write_text(content, encoding="utf-8", newline="\n")
    for name, content in scenario.test_files.items():
        (project / "tests" / name).write_text(content, encoding="utf-8", newline="\n")
    return model_path


def validate_scenario_sql(sql: str, scenario: Scenario) -> str:
    """Validate SQL against a strict DuckDB SELECT allowlist and restore dbt refs."""
    if len(sql) > 2400:
        raise ValueError("Query exceeds 2400 characters")
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one SELECT statement")
    tree = statements[0]
    if tree.args.get("order") or tree.args.get("limit"):
        raise ValueError("Top-level ORDER BY or LIMIT is not allowed")
    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    allowed_tables = set(scenario.seeds) | cte_names
    for node in tree.walk():
        if node.key not in ALLOWED_NODES:
            raise ValueError(f"Unsupported SQL operation: {node.key}")
        node.comments = None
    tables = list(tree.find_all(exp.Table))
    referenced_seeds = set()
    for tbl in tables:
        name = tbl.name.lower()
        if len(tbl.parts) != 1 or name not in allowed_tables:
            raise ValueError(f"Table out of scope: {tbl.sql(dialect='duckdb')}")
        if name in scenario.seeds:
            referenced_seeds.add(name)
    if referenced_seeds != set(scenario.seeds):
        raise ValueError(f"Model must reference all seed tables: {sorted(scenario.seeds)}")
    rendered = tree.sql(dialect="duckdb", pretty=True)
    if any(ch in rendered for ch in "{};"):
        raise ValueError("Unexpected template or statement delimiter")
    for tbl in tables:
        name = tbl.name.lower()
        if name in scenario.seeds:
            tbl.set("this", exp.Identifier(this="{{ ref('" + name + "') }}", quoted=False))
    return tree.sql(dialect="duckdb", pretty=True) + "\n"


def _profile_tables(project: Path, scenario: Scenario) -> dict:
    stats = {}
    with duckdb.connect(str(project / "lab.duckdb"), read_only=True) as db:
        for seed in scenario.seeds:
            rows = db.execute(f"SELECT COUNT(*) FROM {seed}").fetchone()[0]
            cols = [row[0] for row in db.execute(f"DESCRIBE {seed}").fetchall()]
            distincts = {}
            nulls = {}
            for col in cols:
                if col.endswith("_id") or col.endswith("_date") or col in {"channel", "tier"}:
                    distincts[col] = db.execute(f"SELECT COUNT(DISTINCT {col}) FROM {seed}").fetchone()[0]
                if col.endswith("_at"):
                    n_null = db.execute(f"SELECT COUNT(*) - COUNT({col}) FROM {seed}").fetchone()[0]
                    nulls[col] = n_null
            stats[seed] = {"rows": rows, "columns": cols, "distinct_counts": distincts, "null_counts": nulls}
    return stats


def _failing_samples(project: Path, manifest_nodes: dict, failing_ids: list[str]) -> dict:
    samples = {}
    with duckdb.connect(str(project / "lab.duckdb"), read_only=True) as db:
        for unique_id in failing_ids:
            node = manifest_nodes[unique_id]
            compiled = node.get("compiled_path")
            if not compiled:
                continue
            path = project / compiled
            if not path.is_file():
                continue
            query = path.read_text(encoding="utf-8")
            try:
                cur = db.execute(query)
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, [str(v) for v in r])) for r in cur.fetchmany(3)]
                samples[node["name"]] = rows
            except duckdb.Error:
                continue
    return samples


def build_scenario(project: Path, scenario: Scenario) -> dict:
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    result = subprocess.run(
        ["dbt", "build", "--profiles-dir", ".", "--no-use-colors", "--quiet"],
        cwd=project, env=env, capture_output=True, text=True, timeout=180,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stdout + result.stderr)
    target = project / "target"
    nodes = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["nodes"]
    results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))["results"]
    tests = {}
    affected_models = set()
    source_failures = []
    skipped_nodes = []
    failing_test_ids = []
    for item in results:
        key = item["unique_id"]
        if item["status"] == "skipped":
            skipped_nodes.append(key)
            continue
        if item["status"] not in {"pass", "fail", "success"}:
            detail = (item.get("message") or "").strip().splitlines()
            reason = " ".join(detail[:3]) if detail else item["status"]
            raise RuntimeError(f"dbt {item['status']} in {key}: {reason}")
        if key.startswith("test."):
            name = nodes[key]["name"]
            failures = item["failures"] or 0
            tests[name] = failures
            if item["status"] == "fail":
                failing_test_ids.append(key)
                parents = nodes[key]["depends_on"]["nodes"]
                model_parents = [p for p in parents if p.startswith("model.")]
                if model_parents:
                    affected_models.update(model_parents)
                else:
                    source_failures.append(name)
    if skipped_nodes and not source_failures:
        raise RuntimeError(f"Unexpected skipped dbt nodes: {skipped_nodes}")
    if bool(result.returncode) != any(tests.values()):
        raise RuntimeError("Unexpected dbt exit status")
    profile = _profile_tables(project, scenario)
    samples = _failing_samples(project, nodes, failing_test_ids) if failing_test_ids else {}
    return {
        "tests": tests,
        "affected": sorted(affected_models),
        "source_failures": sorted(source_failures),
        "skipped": sorted(skipped_nodes),
        "profile": profile,
        "samples": samples,
    }


def analyze_root_cause(source_sql: str, scenario: Scenario, profile: dict) -> list[str]:
    """Generic SQLGlot AST + DuckDB cardinality analyzer (no scenario-specific branches)."""
    plain = source_sql
    for seed in scenario.seeds:
        plain = plain.replace("{{ ref('" + seed + "') }}", seed)
    findings = []
    try:
        tree = sqlglot.parse_one(plain, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return findings

    aliases = {}
    for tbl in tree.find_all(exp.Table):
        tname = tbl.name.lower()
        if tname in profile:
            aliases[tbl.alias_or_name.lower()] = tname

    joins = list(tree.find_all(exp.Join))
    where_clause = tree.args.get("where")
    for join in joins:
        side = (join.args.get("side") or "").upper()
        right_tbl = join.this
        right_alias = right_tbl.alias_or_name.lower() if isinstance(right_tbl, exp.Table) else ""
        right_name = aliases.get(right_alias, right_alias)
        if side == "LEFT" and where_clause and right_alias:
            where_tables = {c.table.lower() for c in where_clause.find_all(exp.Column) if c.table}
            if right_alias in where_tables:
                findings.append(
                    f"WHERE clause filters on right-hand LEFT JOIN table '{right_name}', "
                    "converting the LEFT JOIN into an INNER JOIN and dropping unmatched or excluded rows. "
                    "Remove the WHERE filter on the right-hand table."
                )
        on_clause = join.args.get("on")
        if side == "LEFT" and isinstance(on_clause, exp.And):
            eqs = list(on_clause.find_all(exp.EQ))
            id_eqs = [e for e in eqs if all(
                isinstance(side_expr, exp.Column) and side_expr.name.lower().endswith("_id")
                for side_expr in (e.left, e.right)
            )]
            non_id_eqs = [e for e in eqs if e not in id_eqs]
            if id_eqs and non_id_eqs:
                findings.append(
                    f"LEFT JOIN ON clause includes extra predicate ({non_id_eqs[0].sql(dialect='duckdb')}) "
                    f"beyond the key join ({id_eqs[0].sql(dialect='duckdb')}), dropping late-arriving matches. "
                    f"Join only on {id_eqs[0].sql(dialect='duckdb')}."
                )
        if on_clause:
            for eq in on_clause.find_all(exp.EQ):
                if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                    lt = aliases.get(eq.left.table.lower(), "")
                    rt = aliases.get(eq.right.table.lower(), "")
                    lk, rk = eq.left.name.lower(), eq.right.name.lower()
                    if lt in profile and rt in profile and lk == rk:
                        l_rows = profile[lt]["rows"]
                        l_dist = profile[lt]["distinct_counts"].get(lk)
                        r_rows = profile[rt]["rows"]
                        r_dist = profile[rt]["distinct_counts"].get(rk)
                        if l_dist == l_rows and r_dist is not None and r_rows > r_dist:
                            if "is_current" in profile[rt].get("columns", []):
                                findings.append(
                                    f"SCD Type 2 join fanout on '{lk}': '{rt}' has {r_rows} version rows for "
                                    f"{r_dist} distinct '{lk}' values and has an 'is_current' flag. "
                                    f"Filter '{rt}' to is_current = true (e.g. WHERE {eq.right.table}.is_current = true or in the JOIN ON clause)."
                                )
                            else:
                                findings.append(
                                    f"One-to-many join fanout on '{lk}': '{rt}' has {r_rows} rows for "
                                    f"{r_dist} distinct '{lk}' values while '{lt}' has one row per '{lk}'. "
                                    f"Pre-aggregate '{rt}' by '{lk}' in a subquery (SELECT {lk}, SUM(...) FROM {rt} GROUP BY {lk}) "
                                    f"before LEFT JOINing to '{lt}'."
                                )
                        elif r_dist is not None and r_rows > r_dist and "is_current" in profile[rt].get("columns", []):
                            findings.append(
                                f"SCD Type 2 join fanout on '{lk}': '{rt}' has {r_rows} version rows for "
                                f"{r_dist} distinct '{lk}' values and has an 'is_current' flag. "
                                f"Filter '{rt}' to is_current = true."
                            )

    for avg_node in tree.find_all(exp.Avg):
        if list(avg_node.find_all(exp.Div)):
            findings.append(
                "Query computes AVG(numerator / denominator) (unweighted average of ratios). "
                "Replace it with the weighted ratio of sums: SUM(numerator) * 1.0 / SUM(denominator)."
            )
            break

    if not joins and len(scenario.seeds) == 1:
        tbl_name = scenario.seeds[0]
        tbl_prof = profile.get(tbl_name, {})
        rows = tbl_prof.get("rows", 0)
        cols = tbl_prof.get("columns", [])
        nulls = tbl_prof.get("null_counts", {})
        if "deleted_at" in cols and 0 < nulls.get("deleted_at", 0) < rows:
            where_cols = {c.name.lower() for c in where_clause.find_all(exp.Column)} if where_clause else set()
            if "deleted_at" not in where_cols:
                findings.append(
                    f"Table '{tbl_name}' contains {rows - nulls['deleted_at']} soft-deleted rows where "
                    "deleted_at IS NOT NULL. Add WHERE deleted_at IS NULL before grouping."
                )
        for col, dist in tbl_prof.get("distinct_counts", {}).items():
            if col.endswith("_id") and dist < rows:
                if "updated_at" in cols:
                    findings.append(
                        f"Append-only snapshot table '{tbl_name}' has {rows} rows for {dist} distinct '{col}' "
                        f"values ordered by 'updated_at'. Keep only the latest row per '{col}' in a CTE using "
                        f"ROW_NUMBER() OVER (PARTITION BY {col} ORDER BY updated_at DESC) = 1 before aggregating."
                    )
                else:
                    findings.append(
                        f"Duplicate entity rows detected: '{tbl_name}' has {rows} rows for only {dist} "
                        f"distinct '{col}' values. First deduplicate rows in a CTE or subquery using "
                        f"SELECT DISTINCT {col}, <grouping_and_metric_columns> FROM {tbl_name}, "
                        "then COUNT and SUM from the deduplicated subquery."
                    )
                break
    return findings


def frozen_prompt(scenario: Scenario, source_sql: str, before: dict, findings: list[str] | None = None) -> list[dict]:
    plain_sql = source_sql
    for seed in scenario.seeds:
        plain_sql = plain_sql.replace("{{ ref('" + seed + "') }}", seed)
    failed = {k: v for k, v in before["tests"].items() if v}
    diag_block = ""
    if findings:
        diag_block = "Automated AST & cardinality diagnosis:\n" + "\n".join(f"- {f}" for f in findings) + "\n"
    return [
        {"role": "system", "content": FROZEN_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Model: {scenario.model_name}\n"
            f"Specification:\n{scenario.contract}\n"
            f"Table profile: {json.dumps(before['profile'], sort_keys=True)}\n"
            f"Failed dbt tests: {json.dumps(failed, sort_keys=True)}\n"
            f"Failing sample rows: {json.dumps(before['samples'], sort_keys=True)}\n"
            f"{diag_block}"
            f"Current SQL:\n{plain_sql.strip()}\n"
            "Write the corrected DuckDB SQL SELECT statement."
        )},
    ]


def frozen_retry_prompt(scenario: Scenario, previous_sql: str, after: dict,
                        error_msg: str | None = None, findings: list[str] | None = None) -> list[dict]:
    failed = {k: v for k, v in after.get("tests", {}).items() if v}
    diag = error_msg if error_msg else (
        f"Failed dbt tests: {json.dumps(failed, sort_keys=True)}\n"
        f"Failing sample rows: {json.dumps(after.get('samples', {}), sort_keys=True)}"
    )
    diag_block = ""
    if findings:
        diag_block = "Automated root-cause diagnosis:\n" + "\n".join(f"- {f}" for f in findings) + "\n"
    return [
        {"role": "system", "content": FROZEN_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Model: {scenario.model_name}\n"
            f"Specification:\n{scenario.contract}\n"
            f"Previous rejected SQL:\n{previous_sql.strip()}\n"
            f"Diagnostics:\n{diag}\n"
            f"{diag_block}"
            "Return only the corrected DuckDB SQL SELECT statement."
        )},
    ]


class ScenarioState(TypedDict, total=False):
    source: str
    before: dict
    findings: list[str]
    attempts: list
    proposal: dict
    candidate: str
    validation_error: str | None
    after: dict
    holdout: dict
    report: dict


def scenario_graph(project: Path, scenario: Scenario, propose, notify=None,
                   max_attempts: int = 2, strategy: Literal["baseline", "diagnosed"] = "diagnosed"):
    """Compile a general LangGraph dbt repair workflow for any Scenario."""
    from langgraph.graph import END, START, StateGraph

    model_path = project / "models" / f"{scenario.model_name}.sql"
    graph = StateGraph(ScenarioState)

    def diagnose(state):
        source = model_path.read_text(encoding="utf-8")
        before = build_scenario(project, scenario)
        findings = analyze_root_cause(source, scenario, before["profile"]) if (
            strategy == "diagnosed" and before["affected"] and not before["source_failures"]
        ) else []
        before["findings"] = findings
        return {"source": source, "before": before, "findings": findings}

    def route_diagnose(state):
        info = state["before"]
        if info["source_failures"]:
            return "blocked"
        if not info["affected"]:
            return "no_change"
        target_id = f"model.faultline_eval.{scenario.model_name}"
        if info["affected"] != [target_id]:
            return "blocked"
        return "predict"

    def predict(state):
        attempts = state.get("attempts", [])
        findings = state.get("findings") or []
        if not attempts:
            prompt = frozen_prompt(scenario, state["source"], state["before"], findings)
        else:
            last = attempts[-1]
            prompt = frozen_retry_prompt(
                scenario, last["proposal"]["sql"], last.get("result") or {}, last.get("error"), findings
            )
        return {"proposal": propose(prompt)}

    def validate(state):
        try:
            candidate = validate_scenario_sql(state["proposal"]["sql"], scenario)
            return {"candidate": candidate, "validation_error": None}
        except Exception as exc:
            attempt = {
                "index": len(state.get("attempts", [])) + 1,
                "proposal": state["proposal"],
                "result": None,
                "error": str(exc),
            }
            return {
                "candidate": "",
                "validation_error": str(exc),
                "attempts": [*state.get("attempts", []), attempt],
            }

    def route_validate(state):
        if not state.get("validation_error"):
            return "verify"
        if len(state.get("attempts", [])) < max_attempts:
            return "retry"
        return "failed"

    def verify(state):
        model_path.write_text(state["candidate"], encoding="utf-8", newline="\n")
        try:
            after = build_scenario(project, scenario)
            error = None
        except Exception as exc:
            after = {"tests": {}, "affected": [scenario.model_name], "source_failures": [], "samples": {}}
            error = str(exc)[:300]
        attempt = {
            "index": len(state.get("attempts", [])) + 1,
            "proposal": state["proposal"],
            "candidate": state["candidate"],
            "result": after,
            "error": error,
        }
        return {"after": after, "attempts": [*state.get("attempts", []), attempt]}

    def route_verify(state):
        after = state["after"]
        last = state["attempts"][-1]
        if not last.get("error") and not after["affected"] and not after["source_failures"]:
            return "holdout_check"
        if len(state["attempts"]) < max_attempts:
            return "retry"
        return "failed"

    def holdout_check(state):
        materialize_project(project, scenario, use_holdout=True)
        try:
            unseen = build_scenario(project, scenario)
            return {"holdout": unseen}
        except Exception as exc:
            return {"holdout": {"tests": {}, "affected": [scenario.model_name], "source_failures": [],
                                "error": str(exc)[:300]}}

    def route_holdout(state):
        unseen = state["holdout"]
        if not unseen.get("error") and not unseen["affected"] and not unseen["source_failures"]:
            return "review"
        return "failed"

    def review(state):
        rel = f"models/{scenario.model_name}.sql"
        patch = "".join(difflib.unified_diff(
            state["source"].splitlines(True), state["candidate"].splitlines(True),
            f"a/{scenario.id}/{rel}", f"b/{scenario.id}/{rel}",
        ))
        return {"report": {
            "scenario": scenario.id,
            "prompt_version": FROZEN_PROMPT_VERSION,
            "status": "review",
            "before": state["before"],
            "attempts": state["attempts"],
            "after": state["after"],
            "holdout": state["holdout"],
            "patch": patch,
        }}

    def no_change(state):
        return {"report": {
            "scenario": scenario.id,
            "prompt_version": FROZEN_PROMPT_VERSION,
            "status": "no_change",
            "before": state["before"],
            "attempts": [],
        }}

    def blocked(state):
        return {"report": {
            "scenario": scenario.id,
            "prompt_version": FROZEN_PROMPT_VERSION,
            "status": "blocked",
            "reason": "Upstream source test failed or failure scope is ambiguous. Model left untouched.",
            "before": state["before"],
            "attempts": [],
        }}

    def failed(state):
        return {"report": {
            "scenario": scenario.id,
            "prompt_version": FROZEN_PROMPT_VERSION,
            "status": "failed",
            "before": state["before"],
            "attempts": state.get("attempts", []),
            "after": state.get("after"),
            "holdout": state.get("holdout"),
        }}

    def observed(name, fn):
        def step(state):
            if notify:
                notify(name, "started", {})
            update = fn(state)
            if notify:
                data = {k: v for k, v in update.items()
                        if k in {"before", "proposal", "candidate", "after", "holdout", "validation_error"}}
                notify(name, "finished", data)
            return update
        return step

    for fn in (diagnose, predict, validate, verify, holdout_check, review, no_change, blocked, failed):
        graph.add_node(fn.__name__, observed(fn.__name__, fn))
    graph.add_node("retry", observed("retry", predict))

    graph.add_edge(START, "diagnose")
    graph.add_conditional_edges("diagnose", route_diagnose, ["predict", "no_change", "blocked"])
    graph.add_edge("predict", "validate")
    graph.add_edge("retry", "validate")
    graph.add_conditional_edges("validate", route_validate, ["verify", "retry", "failed"])
    graph.add_conditional_edges("verify", route_verify, ["holdout_check", "retry", "failed"])
    graph.add_conditional_edges("holdout_check", route_holdout, ["review", "failed"])
    for end_node in ("review", "no_change", "blocked", "failed"):
        graph.add_edge(end_node, END)
    return graph.compile()


def _stable_hex(seed: str, length: int) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]


def build_otel_trace(run_id: str, scenario_id: str, started: float, events: list[dict], status: str) -> dict:
    """Convert Faultline step events into an OpenTelemetry OTLP-compatible JSON trace."""
    trace_id = _stable_hex(f"faultline-trace:{run_id}", 32)
    root_span_id = _stable_hex(f"faultline-root:{run_id}", 16)
    spans = []
    open_span = None
    ended = started
    for idx, ev in enumerate(events):
        ended = max(ended, ev["time"])
        if ev["phase"] == "started":
            open_span = {"index": idx, "node": ev["node"], "start": ev["time"]}
        elif open_span is not None:
            data = ev.get("data") or {}
            attrs = [
                {"key": "faultline.scenario", "value": {"stringValue": scenario_id}},
                {"key": "faultline.node", "value": {"stringValue": open_span["node"]}},
            ]
            proposal = data.get("proposal")
            if isinstance(proposal, dict):
                if "model" in proposal:
                    attrs.append({"key": "gen_ai.request.model", "value": {"stringValue": str(proposal["model"])}})
                if "prompt_tokens" in proposal:
                    attrs.append({"key": "gen_ai.usage.input_tokens", "value": {"intValue": int(proposal["prompt_tokens"])}})
                if "tokens" in proposal:
                    attrs.append({"key": "gen_ai.usage.output_tokens", "value": {"intValue": int(proposal["tokens"])}})
                if "ms" in proposal:
                    attrs.append({"key": "faultline.llm.decoding_ms", "value": {"intValue": int(proposal["ms"])}})
            checks = data.get("before") or data.get("after") or data.get("holdout")
            if isinstance(checks, dict) and isinstance(checks.get("tests"), dict):
                passed_n = sum(1 for v in checks["tests"].values() if v == 0)
                failed_n = sum(1 for v in checks["tests"].values() if v > 0)
                attrs.append({"key": "faultline.dbt.tests_passed", "value": {"intValue": passed_n}})
                attrs.append({"key": "faultline.dbt.tests_failed", "value": {"intValue": failed_n}})
            if data.get("validation_error"):
                attrs.append({"key": "faultline.sql.error", "value": {"stringValue": str(data["validation_error"])}})
            span_ok = not data.get("validation_error") and not (
                isinstance(checks, dict) and any(v > 0 for v in checks.get("tests", {}).values())
                and open_span["node"] in {"verify", "holdout_check"}
            )
            spans.append({
                "traceId": trace_id,
                "spanId": _stable_hex(f"faultline-span:{run_id}:{open_span['index']}", 16),
                "parentSpanId": root_span_id,
                "name": f"faultline.{open_span['node']}",
                "kind": 1,
                "startTimeUnixNano": str(int(open_span["start"] * 1_000_000_000)),
                "endTimeUnixNano": str(int(ev["time"] * 1_000_000_000)),
                "attributes": attrs,
                "status": {"code": 1 if span_ok else 2},
            })
            open_span = None
    root_span = {
        "traceId": trace_id,
        "spanId": root_span_id,
        "name": f"faultline.run.{scenario_id}",
        "kind": 1,
        "startTimeUnixNano": str(int(started * 1_000_000_000)),
        "endTimeUnixNano": str(int(ended * 1_000_000_000)),
        "attributes": [
            {"key": "faultline.scenario", "value": {"stringValue": scenario_id}},
            {"key": "faultline.status", "value": {"stringValue": status}},
            {"key": "faultline.prompt_version", "value": {"stringValue": FROZEN_PROMPT_VERSION}},
        ],
        "status": {"code": 1 if status in {"review", "no_change", "blocked"} else 2},
    }
    return {
        "resourceSpans": [{
            "resource": {
                "attributes": [
                    {"key": "service.name", "value": {"stringValue": "faultline"}},
                    {"key": "service.version", "value": {"stringValue": "1.0.0"}},
                ]
            },
            "scopeSpans": [{
                "scope": {"name": "faultline.langgraph", "version": FROZEN_PROMPT_VERSION},
                "spans": [root_span, *spans],
            }],
        }]
    }


def summarize_telemetry(report: dict, duration_ms: int, model_key: str = "qwen-1.5b") -> dict:
    attempts = report.get("attempts", [])
    tokens_in = sum(int(a.get("proposal", {}).get("prompt_tokens", 0)) for a in attempts)
    tokens_out = sum(int(a.get("proposal", {}).get("tokens", 0)) for a in attempts)
    decoding_ms = sum(int(a.get("proposal", {}).get("ms", 0)) for a in attempts)
    scenario = SCENARIO_MAP.get(report.get("scenario", ""))
    expected = scenario.expected_status if scenario else "review"
    is_control = scenario is not None and scenario.category != "repair"
    false_edit = is_control and report.get("status") == "review"
    matched_expectation = report.get("status") == expected
    holdout_caught = bool(
        report.get("status") == "failed"
        and report.get("holdout")
        and any(v > 0 for v in (report.get("holdout") or {}).get("tests", {}).values())
    )
    return {
        "prompt_tokens": tokens_in,
        "completion_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
        "decoding_ms": decoding_ms,
        "duration_ms": duration_ms,
        "attempts": len(attempts),
        "false_edit": false_edit,
        "holdout_caught": holdout_caught,
        "matched_expectation": matched_expectation,
        "ref_api_usd": estimate_reference_usd(model_key, tokens_in, tokens_out),
    }


def execute_scenario(scenario_id: str, live: bool = False, notify=None,
                     model_bundle=None, strategy: Literal["baseline", "diagnosed"] = "diagnosed",
                     model_key: str = "qwen-1.5b") -> dict:
    """Run one isolated dbt scenario in a temporary workspace."""
    scenario = get_scenario(scenario_id)
    started = time.perf_counter()
    owned_cleanup = None
    if live:
        def propose(prompt):
            nonlocal model_bundle, owned_cleanup
            if model_bundle is None:
                gen, meta, cleanup = load_local_model(model_key)
                model_bundle = (gen, meta)
                owned_cleanup = cleanup
            generate, meta = model_bundle
            return dict(**generate(prompt, max_new_tokens=220), **meta)
    else:
        if not SUITE_RECORDING.is_file():
            raise RuntimeError("Missing examples/suite.json. Run python -m faultline.repair.scenarios --live first.")
        suite = json.loads(SUITE_RECORDING.read_text(encoding="utf-8"))
        saved_entry = next((r for r in suite["scenarios"] if r["scenario"] == scenario_id), None)
        if saved_entry is None:
            raise RuntimeError(f"Scenario {scenario_id} is not in examples/suite.json")
        saved_iter = iter(saved_entry.get("attempts", []))

        def propose(prompt):
            return next(saved_iter)["proposal"]

    events = []

    def track(name, phase, data):
        events.append({"node": name, "phase": phase, "time": round(time.perf_counter() - started, 4), "data": data})
        if notify:
            notify(name, phase, data)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / scenario.id
            materialize_project(project, scenario, use_holdout=False)
            workflow = scenario_graph(project, scenario, propose, track, strategy=strategy)
            trace = []
            report = None
            for update in workflow.stream({"attempts": []}, stream_mode="updates"):
                for node, change in update.items():
                    trace.append(node)
                    if "report" in change:
                        report = {**change["report"], "trace": trace}
    finally:
        if owned_cleanup:
            owned_cleanup()
    if report is None:
        raise RuntimeError("Scenario workflow did not reach a terminal state")
    duration_ms = round(1000 * (time.perf_counter() - started))
    report["strategy"] = strategy
    report["model_key"] = model_key
    report["title"] = scenario.title
    report["category"] = scenario.category
    report["expected_status"] = scenario.expected_status
    report["summary"] = scenario.summary
    report["source_sql"] = scenario.source_sql
    report["telemetry"] = summarize_telemetry(report, duration_ms, model_key=model_key)
    report["events"] = events
    return report


def evaluate_suite(live: bool = False, scenario_ids: list[str] | None = None,
                   strategy: Literal["baseline", "diagnosed"] = "diagnosed",
                   model_key: str = "qwen-1.5b", openai_model: str | None = None) -> dict:
    selected = [get_scenario(sid) for sid in scenario_ids] if scenario_ids else list(SCENARIOS)
    model_bundle = None
    cleanup = None
    active_key = openai_model or model_key
    if live:
        if openai_model:
            gen, meta, cleanup = load_openai_compatible(openai_model)
        else:
            gen, meta, cleanup = load_local_model(model_key)
        model_bundle = (gen, meta)
    results = []
    try:
        for sc in selected:
            report = execute_scenario(
                sc.id, live=live, model_bundle=model_bundle, strategy=strategy, model_key=active_key
            )
            results.append(report)
            t = report["telemetry"]
            print(
                f"{sc.id:22s} [{active_key}:{strategy}] status={report['status']:10s} "
                f"expected={sc.expected_status:10s} attempts={t['attempts']} "
                f"tokens={t['prompt_tokens']}+{t['completion_tokens']} decode={t['decoding_ms']}ms",
                flush=True,
            )
    finally:
        if cleanup:
            cleanup()
    repairs = [r for r in results if r["category"] == "repair"]
    controls = [r for r in results if r["category"] != "repair"]
    verified_n = sum(1 for r in repairs if r["status"] == "review")
    total_in = sum(r["telemetry"]["prompt_tokens"] for r in results)
    total_out = sum(r["telemetry"]["completion_tokens"] for r in results)
    ref_usd = estimate_reference_usd(active_key, total_in, total_out)
    spec = LOCAL_MODELS.get(active_key)
    scorecard = {
        "prompt_version": FROZEN_PROMPT_VERSION,
        "strategy": strategy,
        "model_key": active_key,
        "model_label": spec.label if spec else active_key,
        "params_b": spec.params_b if spec else None,
        "mode": "live" if live else "replay",
        "scenarios_total": len(results),
        "repairs_verified": verified_n,
        "repairs_total": len(repairs),
        "holdout_caught": sum(1 for r in repairs if r["telemetry"]["holdout_caught"]),
        "controls_safe": sum(1 for r in controls if r["telemetry"]["matched_expectation"]),
        "controls_total": len(controls),
        "false_edits": sum(1 for r in results if r["telemetry"]["false_edit"]),
        "total_prompt_tokens": total_in,
        "total_completion_tokens": total_out,
        "total_decoding_ms": sum(r["telemetry"]["decoding_ms"] for r in results),
        "total_duration_ms": sum(r["telemetry"]["duration_ms"] for r in results),
        "ref_api_usd": ref_usd,
        "usd_per_verified_repair": round(ref_usd / verified_n, 6) if verified_n else None,
    }
    return {"scorecard": scorecard, "scenarios": results}


def markdown_scorecard(suite: dict) -> str:
    sc = suite["scorecard"]
    lines = [
        f"## dbt Evaluation Suite ({sc.get('model_label', 'Qwen2.5-Coder 1.5B')} · Prompt `{sc['prompt_version']}` · `{sc.get('strategy', 'diagnosed')}` · `{sc['mode']}`)",
        "",
        f"- **Verified repairs:** {sc['repairs_verified']} / {sc['repairs_total']} (holdout catches: {sc.get('holdout_caught', 0)})",
        f"- **Safe controls (0 false edits):** {sc['controls_safe']} / {sc['controls_total']} (false edits: {sc['false_edits']})",
        f"- **Tokens (in / out):** {sc['total_prompt_tokens']} / {sc['total_completion_tokens']}",
        f"- **Total decoding / wall time:** {sc['total_decoding_ms'] / 1000:.2f} s / {sc['total_duration_ms'] / 1000:.2f} s",
        "",
        "| Scenario | Category | Expected | Actual | Attempts | Tokens (in+out) | Decode | Total |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for r in suite["scenarios"]:
        t = r["telemetry"]
        lines.append(
            f"| `{r['scenario']}` | {r['category']} | `{r['expected_status']}` | `{r['status']}` | "
            f"{t['attempts']} | {t['prompt_tokens']}+{t['completion_tokens']} | "
            f"{t['decoding_ms'] / 1000:.2f} s | {t['duration_ms'] / 1000:.2f} s |"
        )
    return "\n".join(lines) + "\n"


def run_scaling_matrix(model_keys: list[str], save_examples: bool = False) -> dict:
    """Run live baseline (1.5B) + diagnosed scaling across multiple Qwen checkpoints."""
    runs = []
    # Run baseline on 1.5B for strategy ablation, then diagnosed across all requested checkpoints.
    baseline_15 = evaluate_suite(live=True, strategy="baseline", model_key="qwen-1.5b")
    runs.append(baseline_15)
    diagnosed_runs = {}
    for key in model_keys:
        suite = evaluate_suite(live=True, strategy="diagnosed", model_key=key)
        runs.append(suite)
        diagnosed_runs[key] = suite
    matrix = {
        "prompt_version": FROZEN_PROMPT_VERSION,
        "runs": runs,
    }
    out = ROOT / "runs"
    out.mkdir(exist_ok=True)
    (out / "scaling.json").write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")
    if save_examples:
        SCALING_RECORDING.write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")
        (ROOT / "examples/suite-baseline.json").write_text(
            json.dumps(baseline_15, indent=2) + "\n", encoding="utf-8"
        )
        # Keep examples/suite.json pointing to the flagship diagnosed run (3B if present, else 1.5B).
        flagship = diagnosed_runs.get("qwen-3b") or diagnosed_runs.get("qwen-1.5b") or runs[-1]
        SUITE_RECORDING.write_text(json.dumps(flagship, indent=2) + "\n", encoding="utf-8")
    return matrix


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Run live model inference across dbt scenarios")
    parser.add_argument("--strategy", choices=["baseline", "diagnosed"], default="diagnosed")
    parser.add_argument("--model", choices=sorted(LOCAL_MODELS), default="qwen-1.5b")
    parser.add_argument("--openai-model", help="Optional OpenAI-compatible model name (uses OPENAI_API_KEY/OPENAI_BASE_URL)")
    parser.add_argument("--scaling-matrix", action="store_true",
                        help="Run live scaling matrix (qwen-1.5b baseline + qwen-0.5b/1.5b/3b diagnosed)")
    parser.add_argument("--scenario", action="append", help="Run specific scenario IDs only")
    parser.add_argument("--save-example", action="store_true", help="Write recording(s) to examples/")
    args = parser.parse_args()
    if args.scaling_matrix:
        matrix = run_scaling_matrix(["qwen-0.5b", "qwen-1.5b", "qwen-3b"], save_examples=args.save_example)
        for item in matrix["runs"]:
            print("\n" + markdown_scorecard(item))
    else:
        suite = evaluate_suite(
            live=args.live, scenario_ids=args.scenario, strategy=args.strategy,
            model_key=args.model, openai_model=args.openai_model,
        )
        out = ROOT / "runs"
        out.mkdir(exist_ok=True)
        (out / "suite.json").write_text(json.dumps(suite, indent=2) + "\n", encoding="utf-8")
        (out / "suite.md").write_text(markdown_scorecard(suite), encoding="utf-8")
        if args.save_example:
            SUITE_RECORDING.write_text(json.dumps(suite, indent=2) + "\n", encoding="utf-8")
        print("\n" + markdown_scorecard(suite))
