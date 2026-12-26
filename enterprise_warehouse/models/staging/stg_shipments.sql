select shipment_id, order_id, shipped_date, promised_date, delivered_date
from {{ source('raw', 'raw_shipments') }}
