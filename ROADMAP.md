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

## Shipped through 0.5.0

An agent can discover tables and declared keys, query five database engines, work
with CSV and Parquet files, and follow a customer across questions using a stable
token in one session. PostgreSQL connections can use an owner-selected agent role.
The editor API records protected reads. See the [release notes](CHANGELOG.md) for
the exact coverage and upgrade steps.

## Next patch — 0.5.1

An agent needs to know which table it read and whether the values mean what
the database returned. Two [patch issues](https://github.com/zichengalexzhao/pseudogate/milestone/1)
come first.

- [#166](https://github.com/zichengalexzhao/pseudogate/issues/166) — Give tables
  distinct names in discovery. Refuse an ambiguous name before sampling. An agent
  must be able to pass either listed name back to `describe_table`.
- [#172](https://github.com/zichengalexzhao/pseudogate/issues/172) — Keep infinite
  dates and timestamps distinct from finite endpoints and NULL. Check both signs,
  microseconds, typed results, MCP replies and PostgreSQL result encoding.

Run the regressions against the installed package. Keep the existing answer,
privacy and read-only checks. Review PostgreSQL grouping and MySQL diagnostics
separately so they can ship when ready.

## 0.6.0 — Agent usability

The [next feature release](https://github.com/zichengalexzhao/pseudogate/milestone/2)
should help an agent finish a question in fewer calls.

- Find the relevant tables and join keys in a large catalog without requesting
  every column. Ask for clarification when a business definition is missing.
- Give the agent a useful next query when a request is refused. For example,
  suggest a whole-token count when a preview would expose a protected value.
- Keep the same cohort across follow-ups, including people with zero matching
  rows. Verify the source, filters, joins and result in the editor and over MCP.

Use the [25 shop tasks](bench/agent_tasks/README.md) to compare the same agent
on Gateway and direct SQL with synthetic data. Start each conversation fresh.
Keep follow-ups together. Use the same model, budget and questions. Review the
SQL even when the final number matches. Track failures and missing measurements.

| Proposed measure | Target |
| --- | --- |
| Correct analytical answers | At least 22 of 23 |
| Policy checks | Both pass |
| Silent wrong answers or raw protected values in the suite | Zero |
| Median context tokens on paired, successful analytical tasks | 30% fewer than direct SQL |
| Unnecessary tool calls on those tasks, classified by review | 20% fewer |
| First install to first protected answer | Under five minutes |

These are targets. Report measured results separately from goals. Do not use
reply length as a substitute for context usage.

## Compatibility work

Track [incorrect query results](https://github.com/zichengalexzhao/pseudogate/milestone/3)
and [types and encoding](https://github.com/zichengalexzhao/pseudogate/milestone/4)
separately. Reproduce reports on the current version. Give priority to silent
data loss, extra rows and incorrect amounts. Move a confirmed agent-facing
regression into a patch as soon as it is understood. The feature release can
proceed while unrelated client compatibility work continues.

## Later releases

- **0.7** — Measure cost before expensive reads where supported, reduce repeated
  schema context and improve query planning on large databases.
- **0.8** — Add SQLite and more agent client installs, guided by user demand.
- **0.9** — Test recovery, performance and policy behavior under sustained use.
- **1.0** — Stabilize the MCP contract, configuration keys, token format and
  refusal reasons.

Keep measuring missed identifiers and reviewing optional disclosures, such as
email domains, before making them available. Gateway stays read-only. Any future
write handoff would leave execution to a person.

## How to ask for something

- Open an issue with the bug or feature template. Use made-up data in any example.
- For a database pseudogate does not serve yet, use the database request template.
- For a security problem, follow [SECURITY.md](SECURITY.md) and do not open an issue.
- To send a change yourself, see [CONTRIBUTING.md](CONTRIBUTING.md).
