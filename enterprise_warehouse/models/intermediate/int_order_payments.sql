select
    p.order_id,
    count(*) filter (where p.payment_type = 'capture') as installments,
    sum(case when p.payment_type = 'refund' then p.amount_cents else 0 end) as refund_cents,
    sum(p.amount_cents) as paid_cents,
    max(p.settled_date) as last_settled_date
from {{ ref('stg_payments') }} p
group by p.order_id
