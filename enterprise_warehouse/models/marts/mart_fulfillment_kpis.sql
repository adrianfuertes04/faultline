select
    order_date,
    count(*) as order_count,
    count(shipped_date) as shipped_count,
    count(delivered_date) as delivered_count,
    count(*) filter (where is_late) as late_count,
    avg(days_to_ship) as avg_days_to_ship,
    {{ safe_divide('count(*) filter (where not is_late)', 'count(delivered_date)') }} as on_time_rate
from {{ ref('int_fulfillment_sla') }}
group by order_date
