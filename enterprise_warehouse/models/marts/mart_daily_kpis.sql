with daily_sales as (
    select
        o.order_date,
        count(*) as order_count,
        sum(o.order_cents) as booked_cents,
        sum(coalesce(p.paid_cents, 0)) as paid_cents,
        sum(coalesce(p.refund_cents, 0)) as refund_cents
    from {{ ref('stg_orders') }} o
    left join {{ ref('int_order_payments') }} p using (order_id)
    group by o.order_date
), daily_margin as (
    select order_date, sum(margin_cents) as margin_cents
    from {{ ref('int_order_items_enriched') }}
    group by order_date
)
select s.*, m.margin_cents, f.shipped_count, f.late_count, f.on_time_rate
from daily_sales s
join daily_margin m using (order_date)
join {{ ref('mart_fulfillment_kpis') }} f using (order_date)
