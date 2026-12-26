{{ config(materialized='incremental', unique_key='item_id', incremental_strategy='delete+insert') }}

-- The watermark tracks arrival time. A replay can belong to a much older order.
select item_id, order_id, event_date, amount_cents, ingested_at
from {{ ref('stg_order_items') }}
{% if is_incremental() %}
where ingested_at >= (
    select coalesce(max(ingested_at) - interval '7 days', timestamp '1970-01-01')
    from {{ this }}
)
{% endif %}
