select
    i.item_id, i.order_id, i.sku, o.channel, o.order_date,
    i.amount_cents, i.cost_cents,
    i.amount_cents - i.cost_cents as margin_cents
from {{ ref('stg_order_items') }} i
join {{ ref('stg_orders') }} o using (order_id)
