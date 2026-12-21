-- Not tagged itself, but the support_agent exposure reads it.
select id, upper(full_name) as display_name, city
from {{ ref('stg_customers') }}
