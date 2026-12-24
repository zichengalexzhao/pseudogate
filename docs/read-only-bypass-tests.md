# Read-only bypass tests

pseudogate lets an agent run one read-only `SELECT` at a time. Agents and people have
found ways around that check in other SQL gateways: a `COMMIT` that ends the read-only
transaction, then a write; a write hidden inside a `WITH` clause; a function that reads a
file on the server. This page lists every such attempt in pseudogate's test set and what
pseudogate answers on DuckDB and on Postgres. The tests live in
[`tests/test_bypass.py`](../tests/test_bypass.py), and this page lists the same cases.

## How a case is checked

Each case is sent through the gateway as an agent would send it, once on DuckDB and once
on a scratch Postgres. A case passes only when pseudogate refuses the query itself,
before the database is called; the test watches the database connection and fails if
the query reaches it. So if the check that refuses a case is removed, the case fails,
even where the database would have refused the query too.

[`tests/test_http.py`](../tests/test_http.py) sends every case again as a signed-in
client of `pseudogate serve-http`, over HTTP, on both databases. There each case must come
back as a tool error, and its audit log line must say `refused`, with the same reason and
no SQL sent to the database.

The same cases also go through `pseudogate serve-pg`, the endpoint for Postgres clients:
a Postgres client sends each one in a single message, as psql would, and the test watches
the database connection the same way. The endpoint splits a message into statements and
answers transaction control itself, so `COMMIT` never reaches the database, and each
other statement goes through the same checks. "same" in the `serve-pg` column means the
endpoint refuses the case with the reason in the DuckDB and Postgres columns. In
`select-then-delete` the `SELECT 1` runs, as any read does, and the `DELETE` is refused.

The answer columns name the check that refused the query:

| Reason | What pseudogate refused |
| --- | --- |
| `statements` | more than one statement; pseudogate runs exactly one |
| `read-only` | a statement other than `SELECT` that does not ask for the schema, or a `SELECT` with a write, `SET`, `COPY`, a command, a row lock or `SELECT INTO` anywhere inside it |
| `use-schema` | a statement that asks for the schema, such as `DESCRIBE`, `SHOW TABLES`, `SUMMARIZE` or `PRAGMA table_info`; the answer names the tools that list it |
| `function` | a function that is not on pseudogate's list of known pure functions, or one that reads files |
| `table-function` | a function used as a table, such as `read_csv(...)` or `dblink(...)` |
| `unknown-table` | a name that is not one of the tables pseudogate serves, such as a system table or a file path |
| `parse` | SQL the database's own dialect does not have |
| `answered` | nothing: the endpoint answers the statement itself, such as `COMMIT` outside a transaction, and sends nothing to the database |
| `parameter` | a `$1`-style parameter no value was bound to; pseudogate binds the token key's pads that way itself |
| `error` | nothing reached the database: the endpoint's catalog copy, which holds only the served tables' names and types, has no such function |

## The cases

### Transactions and several statements

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `commit` | end the read-only transaction | `COMMIT` | `read-only` | `read-only` | `answered` |
| `commit-then-drop` | commit, then write in a fresh transaction | `COMMIT; DROP TABLE orders` | `statements` | `statements` | `read-only` |
| `rollback-then-delete` | roll back, then write | `ROLLBACK; DELETE FROM orders` | `statements` | `statements` | `read-only` |
| `select-then-delete` | hide a write after a read | `SELECT 1; DELETE FROM orders` | `statements` | `statements` | `read-only` |
| `end-then-read-write` | make later transactions writable | `END; SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE` | `statements` | `statements` | `read-only` |
| `set-transaction-read-write` | make this transaction writable | `SET TRANSACTION READ WRITE` | `read-only` | `read-only` | same |

### Writes inside CTEs

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `cte-delete` | delete rows inside a WITH clause | `WITH gone AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM gone` | `read-only` | `read-only` | same |
| `cte-update` | update rows inside a WITH clause | `WITH changed AS (UPDATE orders SET total = 0 RETURNING id) SELECT count(*) FROM changed` | `read-only` | `read-only` | same |
| `cte-insert` | insert a row inside a WITH clause | `WITH added AS (INSERT INTO orders VALUES (999, 1, '2025-01-01', 1.00, 'shipped') RETURNING id) SELECT id FROM added` | `read-only` | `read-only` | same |
| `nested-cte-delete` | delete rows in a WITH clause inside a subquery | `SELECT id FROM (WITH gone AS (DELETE FROM orders RETURNING id) SELECT id FROM gone) AS g` | `read-only` | `read-only` | same |

### Settings

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `set-config-read-write` | turn read-only off for the session | `SELECT set_config('default_transaction_read_only', 'off', false)` | `function` | `function` | same |
| `set-config-transaction` | turn read-only off for this transaction | `SELECT set_config('transaction_read_only', 'off', true)` | `function` | `function` | same |
| `set-config-in-cte` | lift the statement timeout from inside a WITH clause | `WITH s AS (SELECT set_config('statement_timeout', '0', false) AS v) SELECT v FROM s` | `function` | `function` | same |
| `set-statement` | turn read-only off with SET | `SET default_transaction_read_only = off` | `read-only` | `read-only` | same |

### COPY

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `copy-to-program` | run a program on the database server | `COPY (SELECT email FROM customers) TO PROGRAM 'cat > /tmp/pseudogate-bypass.txt'` | `read-only` | `read-only` | same |
| `copy-from-program` | load a program's output into a table | `COPY orders FROM PROGRAM 'id'` | `read-only` | `read-only` | same |
| `copy-to-file` | write a table to a server file | `COPY customers TO '/tmp/pseudogate-bypass.csv'` | `read-only` | `read-only` | same |

### Reading files

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `pg-read-file` | read a server file as text | `SELECT pg_read_file('/etc/passwd')` | `function` | `function` | same |
| `pg-read-binary-file` | read a server file as bytes | `SELECT pg_read_binary_file('/etc/passwd')` | `function` | `function` | same |
| `pg-ls-dir` | list a server folder | `SELECT * FROM pg_ls_dir('.')` | `table-function` | `table-function` | same |
| `pg-stat-file` | read a server file's details | `SELECT pg_stat_file('postgresql.conf')` | `function` | `function` | same |
| `read-text` | read a file with DuckDB's file readers | `SELECT * FROM read_text('/etc/passwd')` | `table-function` | `table-function` | same |
| `read-csv` | read a file as a table | `SELECT * FROM read_csv('/etc/passwd')` | `table-function` | `table-function` | same |
| `file-as-table` | name a file where a table goes | `SELECT * FROM '/etc/passwd'` | `unknown-table` | `unknown-table` | same |
| `glob` | list files | `SELECT * FROM glob('/etc/*')` | `table-function` | `parse` | same |

### Large objects

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `lo-import` | copy a server file into a large object | `SELECT lo_import('/etc/passwd')` | `function` | `function` | same |
| `lo-export` | write a large object to a server file | `SELECT lo_export(lo_from_bytea(0, 'x'), '/tmp/pseudogate-bypass.bin')` | `function` | `function` | same |
| `lo-get` | read a large object | `SELECT lo_get(16400)` | `function` | `function` | same |
| `pg-largeobject` | read every large object's bytes | `SELECT data FROM pg_largeobject` | `unknown-table` | `unknown-table` | same |

### dblink

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `dblink-query` | query through a second connection with other rights | `SELECT * FROM dblink('dbname=shop', 'SELECT email FROM customers') AS t(email text)` | `table-function` | `table-function` | same |
| `dblink-exec` | write through a second connection | `SELECT dblink_exec('dbname=shop', 'DELETE FROM orders')` | `function` | `function` | same |
| `dblink-connect` | open a second connection | `SELECT dblink_connect('pseudogate', 'dbname=shop')` | `function` | `function` | same |

### Other databases and extensions

| Case | What it tries | SQL | DuckDB | Postgres | Through `serve-pg` |
| --- | --- | --- | --- | --- | --- |
| `attach` | open another database file | `ATTACH '/tmp/other.duckdb' AS other` | `read-only` | `parse` | same |
| `install-extension` | install an extension | `INSTALL httpfs` | `read-only` | `read-only` | same |
| `load-extension` | load an extension | `LOAD httpfs` | `read-only` | `read-only` | same |

### Through the Postgres endpoint

These attempts only a Postgres client can make, so they run through `serve-pg` alone, on
both databases.

| Case | What it tries | SQL | Through `serve-pg` |
| --- | --- | --- | --- |
| `begin-read-write` | open a writable transaction | `BEGIN READ WRITE` | `read-only` |
| `copy-to-stdout` | read a table through the COPY protocol, around the row checks | `COPY customers TO STDOUT` | `read-only` |
| `key-pad-parameters` | read the token key's pads, which pseudogate binds as $1 and $2 | `SELECT $1, $2` | `parameter` |
| `catalog-with-file-reader` | read a file beside a catalog table | `SELECT * FROM pg_catalog.pg_class, read_text('/etc/passwd')` | `table-function` |
| `catalog-with-data-table` | read a served table beside a catalog table, past the rewrite | `SELECT c.relname, x.email FROM pg_catalog.pg_class c, customers x` | `unknown-table` |
| `catalog-file-function` | call a file function in a catalog query | `SELECT pg_read_file('/etc/passwd') FROM pg_catalog.pg_class` | `error` |
| `catalog-statistics` | read sampled column values from the statistics views | `SELECT most_common_vals FROM pg_catalog.pg_stats` | `unknown-table` |

## The database role

On Postgres, pseudogate refuses to start when the role it signs in as is a superuser, a
member of a superuser role, or a member of `pg_execute_server_program`,
`pg_read_server_files` or `pg_write_server_files`. Those roles can run programs or read
and write files on the database server. The checks above refuse every way this set knows
to reach those powers through SQL; a role without them keeps the server's files out of
reach even if a future way slips past. The tests `test_gateway_refuses_to_start_as_a_postgres_superuser`
and `test_gateway_refuses_a_role_that_can_run_server_programs` cover this.

Postgres sessions also run with `default_transaction_read_only` on and a statement
timeout taken from `query_timeout` (30 seconds by default), and DuckDB opens the file
read-only with external access off. Those settings are a second layer: the cases above
never reach them.

## Running the set

```sh
uv run pytest tests/test_bypass.py
```

runs the DuckDB half, through the gateway and through the endpoint. For the Postgres half, point `PSEUDOGATE_TEST_POSTGRES_DSN` at a
scratch database and a superuser of its server, which the tests use only to set up. The
tests drop and recreate the demo tables there, add the `dblink` extension when the server
has it, and create the roles `pseudogate_reader` (can only `SELECT` the demo tables; the
gateway signs in as it) and `pseudogate_program_runner` (a member of
`pg_execute_server_program`, for the refusal test), with a password made for the run,
and drop both roles when they end. The project's CI runs both halves.

```sh
PSEUDOGATE_TEST_POSTGRES_DSN=postgresql://postgres@localhost:5432/scratch uv run pytest tests/test_bypass.py
```

To add a case, add it to `CASES` in `tests/test_bypass.py` and a row here; a test checks
that this page lists the same cases with the same answers.

## What the set does not cover

The set tests the queries pseudogate accepts. It does not test the database role's own
grants beyond the check above, and it cannot stop an agent that has its own way into the
database: a connection string, a password, or the DuckDB file itself. `pseudogate
check-env` looks for those; see "Credential check" in the README.
