select order_id, customer_id, order_date, channel, order_cents
from {{ source('raw', 'raw_orders') }}
where deleted_at is null
