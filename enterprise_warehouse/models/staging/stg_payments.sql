select payment_id, order_id, settled_date, payment_type, amount_cents
from {{ source('raw', 'raw_payments') }}
