# Roadmap

What pseudogate is for, how each goal is checked, and what is being built. It changes
as the work does. It holds no dates and makes no promise about when something ships.

## Goals

1. **Safe by design.** Every case in the read-only bypass set is refused, and the leak
   tests (no raw personal value or token key in a reply, a log line or query text) pass
   on `main`. PHI mode leaves no more identifiers raw in text than its bench ceiling:
   47 of 5,960 on the synthetic health records, 7 of them years it keeps as Safe Harbor
   allows, and none on the made-up traces.
2. **Works first try.** From the start of the README to the first tokens takes at most
   5 minutes, and the daily agent install succeeds.
3. **Easy to find.** Agents given the five fixed prompts find pseudogate.

### How each goal is checked

| Goal | Check |
| --- | --- |
| Safe by design | `tests/test_bypass.py` runs the bypass set (see [docs/read-only-bypass-tests.md](docs/read-only-bypass-tests.md)) and the leak tests in `tests/test_gateway.py` and `tests/test_mcp_server.py` run in CI on every pull request and on `main`. The PHI bench counts identifiers left raw on public synthetic health records and made-up traces; PHI mode may not leave more raw than `bench/phi/phi-ceiling.json` allows, and none on the traces. |
| Works first try | Someone new to the project times the README from its first line to the first tokens, using the made-up demo shop. A daily run installs pseudogate into an agent's MCP client and lists the tables. |
| Easy to find | Once a day, agents are given the five fixed prompts without being told the project's name. The check counts how many of the five lead them to pseudogate. |

## Now: 0.2.x agent setup

Agent setup: the install snippets for each MCP client work word for word, so an agent
reaches its first tokens on the made-up demo shop.

## Next: 0.3

- A Postgres endpoint: a Postgres client such as `psql` connects to pseudogate instead of
  to the database.
- PHI mode. It is opt-in, it can miss PHI, and it is not legal advice.

## Later

What comes later is taken from the issues people open.

## How to ask for something

- Open an issue with the bug or feature template. Use made-up data in any example.
- For a database pseudogate does not serve yet, use the database request template.
- For a security problem, follow [SECURITY.md](SECURITY.md) and do not open an issue.
- To send a change yourself, see [CONTRIBUTING.md](CONTRIBUTING.md).
