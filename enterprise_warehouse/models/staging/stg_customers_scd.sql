select version_id, customer_id, tier, valid_from, valid_to, is_current
from {{ source('raw', 'raw_customers_scd') }}
