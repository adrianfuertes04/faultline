with expected as (
    select channel, sum(order_cents) as cents
    from {{ ref('orders') }}
    group by channel
)
select *
from expected e
full outer join {{ ref('channel_revenue') }} a using (channel)
where e.cents is distinct from a.booked_cents
