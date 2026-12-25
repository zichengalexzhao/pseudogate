---
name: pseudogate
description: Facts about the pseudogate MCP server's tools and tokens. Use when querying a database through pseudogate's schema, list_tables, describe_table or run_query tools, or when a column shows values such as PERSON_ or EMAIL_ followed by hex.
---

# Querying through pseudogate

pseudogate is an MCP server between this agent and a database. It has four tools:
`schema`, `list_tables`, `describe_table` and `run_query`. Start with `schema`.
`run_query` takes one read-only `SELECT` at a time.

## Personal columns come back as tokens

`schema` names the columns that become tokens. `list_tables` and `describe_table` mark them too. A marked column
returns a token like `PERSON_afd1c68414659734` or `EMAIL_ede6d8b11ab23e6d` in place of the
value. With no config file, a column is marked by its name, so a personal column whose name
does not match comes back as stored.

- A token is the same for the same value, in every table and every query. Join, group,
  count and `COUNT(DISTINCT ...)` on token columns as on any other column.
- A token is not reversible and not a placeholder to fill in. A filter that compares a
  token column with a typed value, such as `WHERE email = 'x@y.com'`, is refused. Filter
  on a token from an earlier result instead: `WHERE email = 'EMAIL_ede6d8b11ab23e6d'`.
- A token is its own letters, not the value, so a function on it would read the token. On a
  token column only selecting, `GROUP BY`, `DISTINCT`, `COUNT`, joins, `=`, `<>`, `IN` and
  `IS NULL` against a token, `COALESCE`, `CASE`, `ANY_VALUE`, list and string aggregates, a
  cast to text that keeps the whole token and concatenation run. Anything else, such as
  `ORDER BY`, `MIN`, `lower(email)`, `split_part(email, '@', 2)` or a cast that cuts the
  token, is refused, also through a position such as `ORDER BY 3` into `*`, through a
  name a CTE or subquery gives the column, and through a field read out of a whole row,
  such as `lower(c['email'])`. Sort by another column.
- Columns that are not marked come back as they are, except a column named like a secret, such as `api_key` or `password_hash`. The owner hid it: it is left out of results, and a query that names it is refused. List it under `public:` to serve it as stored.
- Free-text cells can hold names, emails and phone numbers; with free-text cleaning on,
  those parts come back as the same kinds of tokens. Without the presidio extra, cleaning
  finds no names, and `schema` says so.
- A text column marked "detected by values" is cleaned after the query runs, so SQL can
  only select, group, count and test it for `NULL`. A reply shows a cell's first 197
  characters; read on with `substr(column, 198, 200)` in the outermost select list.

## What the tools do

- `schema` returns every table's columns, types, token kinds, primary keys, foreign keys and table notes in one reply, marks a column the owner hid as `hidden`, and has no sample rows. Call it first.
- `list_tables` lists the tables served and marks the columns that become tokens, and names columns the owner hid.
- `describe_table` lists one table's columns, which become tokens, which the owner hid, and sample rows. A hidden column shows no value.
- `run_query` runs a single `SELECT`. Any other statement, a second statement, a file
  read or a write is refused, and a reply is cut at the row, time and byte limits it
  states.

## When a tool reports a problem

A tool that says no database or token key is set means the user has not finished setup;
`list_tables` shows which columns become tokens once the server is running. Passwords and the token key belong in the
plugin's or extension's secret settings, never in the chat.
