select
    o.channel,
    count(*) as order_count,
    sum(o.order_cents) as booked_cents,
    {{ cents_to_dollars('sum(o.order_cents)') }} as booked_dollars,
    sum(coalesce(p.paid_cents, 0)) as paid_cents,
    sum(coalesce(p.refund_cents, 0)) as refund_cents
from {{ ref('stg_orders') }} o
left join {{ ref('int_order_payments') }} p using (order_id)
group by o.channel
