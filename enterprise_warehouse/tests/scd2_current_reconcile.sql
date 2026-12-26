with expected as (
    select customer_id, max(tier) filter (where is_current) as tier,
           count(*) filter (where is_current) as current_count
    from {{ source('raw', 'raw_customers_scd') }}
    group by customer_id
), actual as (
    select customer_id, max(tier) as tier, count(*) as current_count
    from {{ ref('int_customer_current') }}
    group by customer_id
)
select customer_id
from expected e
full join actual a using (customer_id)
where e.current_count is distinct from 1 or a.current_count is distinct from 1
   or e.tier is distinct from a.tier
