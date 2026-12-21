# veilsql

veilsql is an [MCP](https://modelcontextprotocol.io) server that lets an AI agent
query your database while personal columns come back as stable tokens. The
database computes each token with a keyed hash, so raw names, emails and phone
numbers never leave it, and the agent can still join, group and count on them.

```
| full_name               | email                  | orders |
| ----------------------- | ---------------------- | ------ |
| PERSON_afd1c68414659734 | EMAIL_ede6d8b11ab23e6d | 12     |
| PERSON_69474da55045901d | EMAIL_04066821811334fb | 10     |
| PERSON_ed00f4473baf9592 | EMAIL_59e00f8149655aec | 9      |
```

It works with DuckDB, Postgres and BigQuery, and it is read-only.

## Try it

veilsql is not on PyPI yet. From a checkout of this repository, with
[uv](https://docs.astral.sh/uv/) installed:

```sh
uv sync
claude mcp add veilsql -- uv run --directory "$PWD" veilsql --demo
```

`--demo` serves a small shop of made-up people on DuckDB. Ask your agent
"Which customers ordered most?" and it answers with tokens.

Any MCP client works the same way: run `veilsql` over stdio with the options below.

## Tools

| Tool | What it does |
| --- | --- |
| `list_tables` | Tables the agent can read, their descriptions, and which columns come back as tokens |
| `describe_table` | Columns, types, descriptions and three sample rows, already tokenized |
| `run_query` | One read-only `SELECT`, returned as a short table, cut at the row cap with a note |

All three are marked read-only for the client.

## What the agent can and cannot do

Every query is parsed with [sqlglot](https://github.com/tobymao/sqlglot). Each
table with personal columns is replaced by a subquery that turns those columns
into tokens, so everything above it (joins, functions, `SELECT *`, whole-row
references, error messages) sees only tokens.

The agent can:

- join on a personal column: `JOIN newsletter_signups n ON n.email = c.email`
- count people: `COUNT(DISTINCT email)` is the real number
- follow one person across queries: `WHERE email = 'EMAIL_ede6d8b11ab23e6d'`

veilsql refuses, with a message saying what to do instead:

- comparing a personal column with a typed value, such as `WHERE email = 'a@b.com'`
  or `LIKE '%@example.com'`
- anything but a single `SELECT`: writes, DDL, `SELECT INTO`, `FOR UPDATE`,
  `SET`, `COPY`, several statements
- tables it does not serve, system catalogs and statistics views
- table functions, and functions sqlglot does not recognise unless they are on a
  short list of pure ones (this stops `read_csv`, `query_to_xml`, `getenv` and
  the like); add more with `allow_functions`
- query parameters

## Tokens

A token is the kind, an underscore, and the first 16 hex digits of
HMAC-SHA256(key, value), where value is the column's text form in UTF-8. NULL stays
NULL. The same value gives the same token on DuckDB, Postgres and BigQuery
(dates in ISO form).

Set the key in `VEILSQL_TOKEN_KEY` (at least 16 bytes):

```sh
claude mcp add veilsql -e VEILSQL_TOKEN_KEY="$(openssl rand -hex 32)" -- \
  uv run --directory "$PWD" veilsql --duckdb shop.duckdb --config veilsql.yaml
```

Without it veilsql makes a random key and warns that tokens change when the
server restarts. The key reaches the database only as two bind parameters (the
HMAC inner and outer pads), never in query text, and veilsql withholds any reply
that would contain it.

## Configuration

```yaml
# veilsql.yaml
schemas: [main]              # schemas (BigQuery: datasets) to serve
personal:                    # column: token kind
  customers.email: EMAIL
  customers.full_name: PERSON
  sales.customers.phone: PHONE   # schema.table.column
  "*.email": EMAIL               # this column in any table
dbt_manifest: target/manifest.json   # relative to this file
max_rows: 100                # row cap per result
max_bytes: 1000000000        # BigQuery: bytes one query may scan
allow_functions: [jaro_similarity]   # extra functions sqlglot does not know
bigquery:
  datasets: [shop]
  location: US
  policy_tags:               # policy tag name: token kind
    projects/p/locations/us/taxonomies/1/policyTags/2: EMAIL
```

Personal columns come from three places, and a column is personal if any of them
says so:

- `personal` in the config file; the most specific entry sets the kind
- dbt column meta in `manifest.json`: `pii: EMAIL` sets that kind and `pii: true`
  sets `PII`; table and column descriptions show in `list_tables` and
  `describe_table`
- BigQuery policy tags: a tagged column is personal, with the kind from
  `bigquery.policy_tags` or `PII`; a `RECORD` with a tagged field is personal as a whole

Command line options override the file:

```
veilsql (--duckdb PATH | --postgres DSN | --bigquery PROJECT | --demo)
        [--config FILE] [--dbt-manifest FILE] [--schema NAME]...
        [--max-rows N] [--max-bytes N]
```

Keep a Postgres password in `PGPASSWORD` or `~/.pgpass`, not in the DSN. BigQuery
uses Application Default Credentials.

## Read-only and limits

- DuckDB opens the file read-only with external access off.
- Postgres sessions run read-only with a 30-second statement timeout. Connect as
  a role that can only `SELECT` the tables you serve.
- BigQuery dry-runs each query first and refuses it before it runs when it would
  scan more than `max_bytes`; the real job also carries `maximum_bytes_billed`.
- Results stop at `max_rows` rows, with a note that rows were cut.

## Known limits

- A view is served like a table. Label the personal columns of a view too, or an
  unlabeled view over a personal table returns raw values. A `*.column` entry
  covers a column name everywhere.
- Columns you do not label come back as they are. A city, a postcode and a date
  together can still point to one person.
- Tokens are pseudonyms. Anyone with the key can compute the token of a value
  they already know. Keep the key secret, and change it to unlink old tokens.
- If Postgres logs statements with their parameters (`log_statement` or
  `log_min_duration_statement`), the pads are logged. Set
  `log_parameter_max_length = 0` for the veilsql role.
- BigQuery keeps query parameters in the job's metadata, so principals who can
  read the project's jobs can read the pads.
- Expressions over a personal column work on the token: `upper(email)` returns
  the uppercased token and `length(email)` its length.

## Development

```sh
uv sync
uv run pytest
```

The tests use the demo shop in `src/veilsql/demo/shop.sql`, where every person is
made up. Optional suites:

- Postgres: set `VEILSQL_TEST_POSTGRES_DSN` to a throwaway database. The tests
  drop and recreate the demo tables there and change its `DateStyle`; with the
  `pg_stat_statements` extension installed they also read query history.
- BigQuery: set `VEILSQL_TEST_BIGQUERY_PROJECT` to a project (a free sandbox
  works). The tests load the demo tables into `VEILSQL_TEST_BIGQUERY_DATASET`
  (default `veilsql_demo`). They use Application Default Credentials, or an access
  token in `VEILSQL_TEST_BIGQUERY_ACCESS_TOKEN`.

`src/veilsql/demo/manifest.json` comes from the dbt project in
`examples/shop_dbt`: run `dbt parse` there with a `shop_demo` profile for
dbt-duckdb, then copy `target/manifest.json` and trim it to the three sources.

## License

Apache-2.0
