select customer_id, tier, valid_from
from {{ ref('stg_customers_scd') }}
where is_current = true
