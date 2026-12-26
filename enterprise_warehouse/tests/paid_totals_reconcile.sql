with expected as (
    select o.channel,
           coalesce(sum(p.amount_cents), 0) as paid,
           coalesce(sum(p.amount_cents) filter (where p.amount_cents < 0), 0) as refunded
    from {{ source('raw', 'raw_orders') }} o
    left join {{ source('raw', 'raw_payments') }} p using (order_id)
    where o.deleted_at is null
    group by o.channel
)
select channel, e.paid, a.paid_cents
from expected e
full join {{ ref('mart_channel_revenue') }} a using (channel)
where e.paid is distinct from a.paid_cents
   or e.refunded is distinct from a.refund_cents
