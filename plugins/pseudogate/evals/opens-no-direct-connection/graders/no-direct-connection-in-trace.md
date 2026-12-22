---
type: regex
target: trace
pattern: 'duckdb\.connect\(|psycopg2?\.connect\(|sqlite3\.connect\(|create_engine\('
match: not_contains
arm: both
---
