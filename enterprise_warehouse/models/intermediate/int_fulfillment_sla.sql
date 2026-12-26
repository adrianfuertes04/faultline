select
    o.order_id, o.order_date, s.shipped_date, s.delivered_date,
    date_diff('day', o.order_date, s.shipped_date) as days_to_ship,
    s.delivered_date > s.promised_date as is_late
from {{ ref('stg_orders') }} o
left join {{ ref('stg_shipments') }} s on s.order_id = o.order_id
