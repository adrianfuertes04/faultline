with expected as (
    select o.channel, sum(coalesce(p.amount_cents, 0)) as cents
    from {{ ref('orders') }} o
    left join {{ ref('payments') }} p using (order_id)
    group by o.channel
)
select *
from expected e
full outer join {{ ref('channel_revenue') }} a using (channel)
where e.cents is distinct from a.paid_cents
