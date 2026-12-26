with expected as (
    select c.customer_id, c.tier, count(o.order_id) as orders,
           coalesce(sum(o.order_cents), 0) as booked
    from {{ source('raw', 'raw_customers_scd') }} c
    left join {{ source('raw', 'raw_orders') }} o
      on o.customer_id = c.customer_id and o.deleted_at is null
    where c.is_current
    group by c.customer_id, c.tier
)
select customer_id, e.orders, a.order_count
from expected e
full join {{ ref('mart_customer_ltv') }} a using (customer_id)
where e.orders is distinct from a.order_count or e.booked is distinct from a.booked_cents
   or e.tier is distinct from a.tier
