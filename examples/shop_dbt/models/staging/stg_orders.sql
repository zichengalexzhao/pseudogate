select id, customer_id, ordered_on, total, status
from {{ source('shop', 'orders') }}
