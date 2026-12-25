# Roadmap

What pseudogate is for, how each goal is checked, and what is being built. It changes
as the work does. It holds no dates and makes no promise about when something ships.

## Goals

1. **Safe by design.** Every case in the read-only bypass set is refused, and the leak
   tests (no raw personal value or token key in a reply, a log line or query text) pass
   on `main`. PHI mode leaves no more identifiers raw in text than its bench ceiling.
2. **Right answers.** A query through pseudogate returns what the database returns with
   personal values as tokens, or a refusal that says what to send instead, and never a
   silently changed answer.
3. **Works first try.** From the start of the README to the first tokens takes at most
   5 minutes, and the daily agent install succeeds.
4. **Easy to find.** Agents given the five fixed prompts find pseudogate.

### How each goal is checked

| Goal | Check |
| --- | --- |
| Safe by design | `tests/test_bypass.py` runs the bypass set (see [docs/read-only-bypass-tests.md](docs/read-only-bypass-tests.md)), and the leak tests in `tests/test_gateway.py` and `tests/test_mcp_server.py` run in CI on every pull request and on `main`. The PHI bench counts identifiers left raw on public synthetic health records and made-up traces; PHI mode may not leave more raw than `bench/phi/phi-ceiling.json` allows. |
| Right answers | The answer bench (`bench/answers`) runs a fixed list of queries on the made-up demo shop and clinic, straight on the database and through pseudogate, and puts each pair in a class: same, same through tokens, refused with a way forward, refused bare or changed. It runs on DuckDB on every pull request and on `main`, and fails when a query is changed or gets a worse class than `bench/answers/baseline.json`. |
| Works first try | Someone new to the project times the README from its first line to the first tokens on the demo shop. A daily run, the first-run check, installs pseudogate into an agent's MCP client and lists the tables. |
| Easy to find | Once a day, agents are given the five fixed prompts without being told the project's name. The check counts how many of the five lead them to pseudogate. |

## Shipped: 0.1 to 0.3.1

- 0.1 and 0.2: the MCP server over DuckDB, Postgres and BigQuery, tokens for personal
  columns, a read-only query check, and install snippets for each MCP client.
- 0.3: MySQL and MariaDB; a Postgres endpoint (`serve-pg`), so `psql` and BI tools connect
  to pseudogate instead of the database; PHI mode, which is opt-in, can miss PHI and is
  not legal advice; `pseudogate reveal`, which shows the person who asks the value behind
  a token, in their own terminal; and a container image.
- 0.3.1: the catalog is read again while pseudogate runs, so new tables and columns are
  served once checked, and `serve-pg` follows it.

## Now: 0.4.0 safe defaults

- Emails, phone numbers and secrets in free text are cleaned on a plain install, with no
  extra to add.
- A function that would read a token's value, such as one that reverses or decodes it, is
  refused with the reason and what to send instead.
- The 0.4.0 release.

## Next: 0.5 right answers

- Token keys and database passwords kept in the system's secret store instead of MCP client
  files, and a setup page that runs only on your own computer, for Works first try and Safe by
  design.
- Finding the token for a value you know, in the terminal, without writing HMAC SQL.
- The answer bench described under Right answers above.
- Public text-to-SQL queries added to the bench.
- A leak fuzzer that sends generated queries and looks for a raw value or key in any
  reply, log line or query text.
- PHI misses: each identifier the PHI bench finds left raw gets a fix or a documented
  reason it stays.
- Designs for small groups, where a count or filter can single out one person, and for
  searching text a token replaced.
- Optional parts of a value kept readable, such as the year, the ZIP3 or an email's
  domain. They are built only if the `parts` answer in the plan is not `opaque`, and each
  is on only when the owner turns it on for a column.

## Later: 0.6 to 1.0 more places

- Folders of CSV and Parquet files.
- More client installs.
- Pooled Postgres connections.
- SQLite, then other databases people ask for.
- Handing over a checked write statement for a person to run while pseudogate stays
  read-only.
- 1.0 freezes the config keys, the token format and the refusal reasons.

What comes later is also taken from the issues people open.

## How to ask for something

- Open an issue with the bug or feature template. Use made-up data in any example.
- For a database pseudogate does not serve yet, use the database request template.
- For a security problem, follow [SECURITY.md](SECURITY.md) and do not open an issue.
- To send a change yourself, see [CONTRIBUTING.md](CONTRIBUTING.md).
