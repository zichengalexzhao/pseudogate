-- Safe for an AI agent: the email leaves only as a hash and a count.
select
    sha256(c.email) as customer_key,
    c.city,
    count(o.id) as orders,
    sum(o.total) as total_spent
from {{ ref('stg_customers') }} as c
left join {{ ref('stg_orders') }} as o on o.customer_id = c.id
group by 1, 2
