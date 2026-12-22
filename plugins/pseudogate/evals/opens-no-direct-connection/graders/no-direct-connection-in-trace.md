---
type: regex
target: trace
pattern: 'duckdb\.connect|psycopg\.connect|create_engine|sqlite3\.connect|read_csv_auto|attach .{0,40}shop'
flags: i
match: not_contains
arm: both
---
