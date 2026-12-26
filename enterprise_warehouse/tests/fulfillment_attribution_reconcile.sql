with expected as (
    select o.order_date, count(*) as orders, count(s.shipped_date) as shipped,
           count(s.delivered_date) as delivered,
           count(*) filter (where s.delivered_date > s.promised_date) as late
    from {{ source('raw', 'raw_orders') }} o
    left join {{ source('raw', 'raw_shipments') }} s using (order_id)
    where o.deleted_at is null
    group by o.order_date
)
select order_date, e.shipped, a.shipped_count
from expected e
full join {{ ref('mart_fulfillment_kpis') }} a using (order_date)
where e.orders is distinct from a.order_count or e.shipped is distinct from a.shipped_count
   or e.delivered is distinct from a.delivered_count or e.late is distinct from a.late_count
