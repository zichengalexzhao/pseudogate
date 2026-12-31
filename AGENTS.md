# Instructions for agents working on pseudogate

pseudogate is an MCP server between an AI agent and DuckDB, Postgres, MySQL, MariaDB or
BigQuery. Read [CONTRIBUTING.md](CONTRIBUTING.md) first; it holds the pull request and design
rules.

## Set up and test

```sh
uv sync
uv run pytest
```

The default run needs no database. Optional suites run only when you set a variable, and
only against a throwaway database or sandbox project:

- Postgres: `PSEUDOGATE_TEST_POSTGRES_DSN` (a superuser of a scratch server).
- MySQL and MariaDB: `PSEUDOGATE_TEST_MYSQL_URL` and `PSEUDOGATE_TEST_MARIADB_URL` (root of a
  scratch server, with its database in the URL).
- BigQuery: `PSEUDOGATE_TEST_BIGQUERY_PROJECT`, and `PSEUDOGATE_TEST_BIGQUERY_DATASET`
  if you want a scratch dataset prefix other than `pseudogate_demo`.

README.md, under Development, says what each suite creates and drops.

## Data

Use made-up data only: the demo shop in `src/pseudogate/demo/shop.sql` and the clinic in
`src/pseudogate/demo/clinic.sql`. Never put a real person's data, a real database address, a
password or a token key in a test, a fixture, an example, an issue or a pull request.

## Before you push

Follow the Pull requests and Design rules sections of [CONTRIBUTING.md](CONTRIBUTING.md).
`site/llms.txt` links each README section, and a test checks that, so a new section needs a
line there.
