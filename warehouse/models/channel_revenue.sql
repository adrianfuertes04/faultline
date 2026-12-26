select
    o.channel,
    sum(o.order_cents) as booked_cents,
    sum(coalesce(p.amount_cents, 0)) as paid_cents
from {{ ref('orders') }} o
left join {{ ref('payments') }} p on o.order_id = p.order_id
group by o.channel
