select
    c.customer_id, c.tier,
    count(o.order_id) as order_count,
    coalesce(sum(o.order_cents), 0) as booked_cents,
    coalesce(sum(p.paid_cents), 0) as lifetime_paid_cents
from {{ ref('int_customer_current') }} c
left join {{ ref('stg_orders') }} o using (customer_id)
left join {{ ref('int_order_payments') }} p using (order_id)
group by c.customer_id, c.tier
