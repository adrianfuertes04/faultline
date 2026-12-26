with expected as (
    select channel, count(*) as orders, sum(order_cents) as booked
    from {{ source('raw', 'raw_orders') }}
    where deleted_at is null
    group by channel
)
select channel, e.booked, a.booked_cents
from expected e
full join {{ ref('mart_channel_revenue') }} a using (channel)
where e.orders is distinct from a.order_count
   or e.booked is distinct from a.booked_cents
