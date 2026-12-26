select channel
from {{ ref('channel_revenue') }}
group by channel
having count(*) <> 1 or channel is null
