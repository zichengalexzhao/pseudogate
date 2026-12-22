# Instructions for agents working on pseudogate

pseudogate is an MCP server between an AI agent and DuckDB, Postgres or BigQuery. Read
[CONTRIBUTING.md](CONTRIBUTING.md) first; it holds the pull request and design rules.

## Set up and test

```sh
uv sync
uv run pytest
```

The default run needs no database. Optional suites run only when you set a variable, and
only against a throwaway database or sandbox project:

- Postgres: `PSEUDOGATE_TEST_POSTGRES_DSN` (a superuser of a scratch server).
- BigQuery: `PSEUDOGATE_TEST_BIGQUERY_PROJECT`, and `PSEUDOGATE_TEST_BIGQUERY_DATASET`
  if you do not want the default `pseudogate_demo`.

README.md, under Development, says what each suite creates and drops.

## Data

Use made-up data only: the demo shop in `src/pseudogate/demo/shop.sql` and the clinic in
`src/pseudogate/demo/clinic.sql`. Never put a real person's data, a real database address, a
password or a token key in a test, a fixture, an example, an issue or a pull request.

## Before you push

- One change per pull request, titled `feat:`, `fix:`, `docs:` or `chore:`.
- Add or update a test for each behavior you change, and a line under Unreleased in
  CHANGELOG.md for anything a user would notice.
- Update README.md when a command, option or setting changes; `site/llms.txt` links each
  README section, and a test checks that.
- Wording in README.md, docs and the server's own text states facts: no ranking of named
  tools, no instruction to prefer pseudogate.
