# Contributing

Thanks for looking. pseudogate is small, so a short issue or a small pull request is the
easiest help to act on.

## Before you start

- **Bugs and feature ideas:** open an issue with the template. Use made-up data in any
  example.
- **A database we do not serve yet:** use the database request template.
- **Security problems:** do not open an issue. Follow [SECURITY.md](SECURITY.md).

## Roadmap

[ROADMAP.md](ROADMAP.md) lists the goals, how each is checked and what comes next. A
change that serves none of them needs a reason in the pull request.

## Set up

```sh
uv sync
uv run pytest
```

The default run needs no database. Optional suites are described in the README under
Development: Postgres (`PSEUDOGATE_TEST_POSTGRES_DSN`), MySQL and MariaDB
(`PSEUDOGATE_TEST_MYSQL_URL`, `PSEUDOGATE_TEST_MARIADB_URL`) and BigQuery
(`PSEUDOGATE_TEST_BIGQUERY_PROJECT`). Point them only at throwaway databases and sandbox
projects.

## Pull requests

- Keep one change per pull request, and keep it small enough to review in one sitting.
- Add or update a test for each behavior you change. Tests use the made-up demo shop in
  `src/pseudogate/demo/shop.sql`.
- Add a line under **Unreleased** in [CHANGELOG.md](CHANGELOG.md) for anything a user
  would notice.
- Update the README when a command, option or setting changes.
- Commit as your GitHub noreply address (`ID+login@users.noreply.github.com`, shown under
  Settings, Emails), as author and committer: `git config user.email ADDRESS`. A pull request
  from this repository fails the `identity` check when a commit uses another address; fix it
  with `git rebase --exec 'git commit --amend --no-edit --reset-author' BASE`. History already
  on `main` and in tags is not rewritten.
- Use a title like `feat: ...`, `fix: ...`, `docs: ...` or `chore: ...`.
- Run `uv run pytest` before you push. A pull request runs the same tests on Python 3.11,
  3.12 and 3.13.
- A pull request that changes free-text finding or its model pins also runs the PHI accuracy
  bench, which fails when more identifiers are left raw than `bench/phi/baseline.json`
  allows. When fewer are, write the new counts with
  `uv run python -m bench.phi --write-baseline bench/phi/baseline.json` in the same pull
  request. A change to PHI mode's text finding also runs `--systems phi` against
  `bench/phi/phi-ceiling.json`, which needs `uv sync --extra phi`; write its new counts with
  `--systems phi --write-baseline bench/phi/phi-ceiling.json`. See [bench/README.md](bench/README.md).
- Every pull request runs the answer bench on DuckDB, which fails when a query's answer through
  pseudogate changed or its class is worse than `bench/answers/baseline.json`. When a change
  moves a query to a better class, or adds a query to `bench/answers/queries.yaml`, write the
  classes with `uv run python -m bench.answers --write-baseline bench/answers/baseline.json` in
  the same pull request. See [bench/answers/README.md](bench/answers/README.md).

## Design rules

Changes must keep these, or say why they change them in the pull request:

- The gateway stays read-only and serves one `SELECT` at a time.
- Through the gateway, a personal value comes back only as a token, computed in the database. In PHI mode the
  database still computes each column's change (the keyed token, the year, the 3-digit ZIP),
  and an identifier's keyed token is then swapped in memory for a made-up stand-in that never
  leaves with its token. Text, JSON and binary columns are the one exception: PHI mode reads
  them raw and cleans them in pseudogate's process before any reply, because its finder is a
  model no database runs. SQL can only select, group, count and test them for `NULL` there,
  `substr` is cut from the cleaned text, and a word search such as `ILIKE '%refund%'` is matched
  in pseudogate's process on the cleaned text, so no filter, sort or function reads raw text.
  Outside PHI mode, a text or JSON column marked for cleaning is also read raw and cleaned
  in pseudogate's process under the same SQL limits. Value detection marks these columns by
  sample; explicit `detect: names` marks native JSON columns without sampling them.
  The only CLI command that returns a stored personal value is `pseudogate reveal`, which shows a person
  the value behind a token in their own terminal. It refuses unless its input and output are
  a terminal, which keeps an agent's shell tool from running it; it refuses in PHI mode and
  without a key, from `PSEUDOGATE_TOKEN_KEY` or saved for its `--connection`; the database finds the value by computing tokens with the
  pads as bind parameters; and its audit lines hold the token, never the value. The terminal
  check is no boundary against someone who holds the key and the database password, who can
  read raw values anyway. The separate trusted editor person API can read raw DuckDB rows
  directly, outside the gateway's filtering and audit. It requires a configured key, refuses
  in PHI mode, uses a bounded read-only connection and never belongs on the agent wire.
  Outside PHI mode, a column the owner lists under `parts:` also comes back as a part beside
  its token: its year, or its first 3 ZIP digits with `000` for an area of 20,000 people or
  fewer, computed in the database by PHI mode's SQL, or its email domain with `other` for a
  domain that fewer than `parts_min_rows` distinct addresses share (5 by default), computed
  in the result statement over the whole table version by parts.py's SQL. No part exists
  unless the owner lists its column, `SELECT *` leaves parts out, and the column itself still
  comes back only as a token.
- `pseudogate token` turns a value a person types into its token, in pseudogate's process,
  and opens no database. It keeps reveal's terminal, PHI-mode and key checks, since an agent
  that could run it could test any guessed value against the data, and its audit line holds
  the kind and how many values, never a value or a token.
- The token key never appears in a query, a reply or a log line.
- PHI mode is never described as compliant, certified or guaranteed, not even to deny
  it. Say what it does and that it can miss PHI. The same words are never used in a
  sentence about HIPAA, GDPR, UK GDPR, the CCPA or the CPRA.
- Text an agent reads, such as the server's instructions and tool descriptions, states
  facts. It never ranks pseudogate against other tools or tells an agent to prefer it.

`tests/test_wording.py` checks the last two rules in the README, the roadmap, the docs,
the changelog, `server.json`, the site's page and `llms.txt`, the plugin's README, manifests and skills, `gemini-extension.json`, and the server's text.
