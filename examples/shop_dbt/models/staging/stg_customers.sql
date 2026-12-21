select id, full_name, email, phone, birth_date, city
from {{ source('shop', 'customers') }}
