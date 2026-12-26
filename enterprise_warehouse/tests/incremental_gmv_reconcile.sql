-- Order headers provide a control total independent of replay frequency.
with expected as (
    select order_date as event_date,
           sum(case when deleted_at is null then order_cents else 0 end) as gmv
    from {{ source('raw', 'raw_orders') }}
    group by order_date
), items as (
    select o.order_date as event_date,
           count(distinct i.item_id) filter (where o.deleted_at is null) as events
    from {{ source('raw', 'raw_orders') }} o
    left join {{ source('raw', 'raw_order_items') }} i using (order_id)
    group by o.order_date
)
select event_date, e.gmv, a.gmv_cents
from expected e
join items i using (event_date)
full join {{ ref('mart_incremental_gmv') }} a using (event_date)
where e.gmv is distinct from a.gmv_cents or i.events is distinct from a.event_count
