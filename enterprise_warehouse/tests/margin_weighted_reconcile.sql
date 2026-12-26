with expected as (
    select o.channel, sum(i.amount_cents) as revenue,
           sum(i.amount_cents - i.cost_cents) / nullif(sum(i.amount_cents), 0) as rate
    from {{ ref('stg_order_items') }} i
    join {{ ref('stg_orders') }} o using (order_id)
    group by o.channel
)
select channel, e.rate, a.margin_rate
from expected e
full join {{ ref('mart_margin_analytics') }} a using (channel)
where e.revenue is distinct from a.revenue_cents
   or (e.rate is null) <> (a.margin_rate is null)
   or abs(e.rate - a.margin_rate) > 1e-10
