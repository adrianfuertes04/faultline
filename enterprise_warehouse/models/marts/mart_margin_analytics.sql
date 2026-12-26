select
    channel,
    sum(amount_cents) as revenue_cents,
    sum(cost_cents) as cost_cents,
    sum(margin_cents) as margin_cents,
    {{ safe_divide('sum(margin_cents)', 'sum(amount_cents)') }} as margin_rate
from {{ ref('int_order_items_enriched') }}
group by channel
