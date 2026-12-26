{{ config(materialized='incremental', unique_key='event_date', incremental_strategy='delete+insert') }}

-- Rebuild whole business dates, including unchanged items on backfilled days.
with events as (
    select * from {{ ref('int_daily_incremental_events') }}
), changes as (
    select event_date, ingested_at as changed_at from events
    union all
    select order_date, deleted_at from {{ source('raw', 'raw_orders') }}
    where deleted_at is not null
), affected_dates as (
    select distinct event_date from changes
    {% if is_incremental() %}
    where changed_at >= (
        select coalesce(max(last_ingested_at) - interval '7 days', timestamp '1970-01-01')
        from {{ this }}
    )
    {% endif %}
)
select
    e.event_date,
    count(o.order_id) as event_count,
    sum(case when o.order_id is not null then e.amount_cents else 0 end) as gmv_cents,
    max(e.ingested_at) as last_ingested_at
from events e
join affected_dates d using (event_date)
left join {{ ref('stg_orders') }} o using (order_id)
group by e.event_date
