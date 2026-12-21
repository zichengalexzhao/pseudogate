-- Not safe: min() returns a real email, so the label travels with it.
select
    c.city,
    count(*) as customers,
    min(c.email) as sample_email
from {{ ref('stg_customers') }} as c
group by 1
