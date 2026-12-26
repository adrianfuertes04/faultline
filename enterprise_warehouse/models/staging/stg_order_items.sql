-- Backfills replay a business key with a new ingestion ID.
select item_id, order_id, event_date, sku, amount_cents, cost_cents, ingested_at
from {{ source('raw', 'raw_order_items') }}
{{ dedup_latest('item_id', 'ingested_at', 'ingestion_id') }}
