<!-- Draft for the maintainer to review. Not published. -->

# Let your AI agent query the database without seeing the people in it

When you point an AI agent at a database, it reads whatever the query returns. That
includes names, emails and phone numbers. The usual fixes each give something up:
block the columns and the agent cannot join on them, hash them with a fresh salt for
every query and the agent cannot follow one customer across two queries, or hand it
a copy of the data that you have to keep in sync.

veilsql is a small MCP server that sits between the agent and the database. It
rewrites each query so that columns you label as personal come back as tokens, made
inside the database with a keyed hash. The raw values never leave it.

## What the agent sees

```
| full_name               | email                  | orders |
| ----------------------- | ---------------------- | ------ |
| PERSON_afd1c68414659734 | EMAIL_ede6d8b11ab23e6d | 12     |
| PERSON_69474da55045901d | EMAIL_04066821811334fb | 10     |
```

The same email gives the same token in every query, on DuckDB, Postgres and
BigQuery. So the agent can still:

- join two tables on an email column,
- run `COUNT(DISTINCT email)` and get the real number of people,
- follow one person across queries by filtering on their token.

It cannot filter with a typed value (`WHERE email = 'a@b.com'`), which would let it
guess its way to a raw value. It cannot write, run several statements, call
functions that read files, or read tables you did not list. Errors tell the agent
what to change, so it fixes the query instead of giving up.

## Try it in one line

```sh
claude mcp add veilsql -- uvx veilsql --demo
```

The demo is a small shop of made-up people. Ask "Which customers ordered most?".

## How it works

Each query is parsed with sqlglot. Every table with personal columns is replaced by a
subquery that turns those columns into tokens, so joins, functions, `SELECT *` and
error messages above it only ever see tokens. The key reaches the database as bind
parameters, never in query text, and a test checks that it does not show in query
history or in the server's log. Text cells that hold names, emails or phone numbers
can be cleaned with Presidio, with the same tokens as the labeled columns.

## Catching the leak earlier, in dbt

`veilsql flow` is a check for dbt projects. It follows personal columns through your
models and fails a pull request when one reaches a table an agent reads without
being hashed or masked. It runs as a GitHub Action and reports in SARIF and as a
pull request comment.

## What it does not do

I would rather you know this before you trust it.

- Tokens are pseudonyms. Someone with the key can compute the token of a value they
  already know. Keep the key secret.
- Columns you do not label come back as they are. A city, a postcode and a date
  together can still point to one person. `veilsql suggest` helps find columns to
  label, but it is a guess.
- Free-text cleaning is a model's guess and can miss a name.
- Postgres and BigQuery can record query parameters in their logs, which hold the
  key pads. The README says how to turn it off on Postgres; on BigQuery, anyone who can read the
  project's jobs can read them.
- It is read-only and does not turn tokens back into values.

## Links

- Code and docs: https://github.com/zichengalexzhao/veilsql
- PyPI: https://pypi.org/project/veilsql/
- MCP registry name: io.github.zichengalexzhao/veilsql

Feedback and bug reports are welcome as issues.
