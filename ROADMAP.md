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

## Shipped through 0.6.0

An agent can discover declared keys, search multiple table and column names,
follow a protected cohort across questions and recover from some refusals.
See the [release notes](CHANGELOG.md) for coverage and upgrade steps.

## 0.7.0 — Complete, compact discovery for agents

The owner governs names, explanations and business definitions. Gateway reports
facts, protects values and enforces read-only execution. The agent chooses
tables, joins and calculations. A question about doctor revenue must leave
claims and every other authorized table discoverable, even when the question
never mentions them. Search is optional navigation.

### Catalog at the start of analysis

- Supply every usable table, field, type, declared key pair and protection mode
  before inspecting rows. Exclude samples and value hints. Keep the existing
  MCP tools, optional search and detailed schema working.
- Separate permission to disclose metadata, query a field and see its raw
  values. A tokenized name or phone remains selectable. Only disclose restricted
  metadata the owner explicitly permits. Never widen a database grant.
- Distinguish what the server supplies from what the host loads. For oversized
  catalogs, expose counts, explicit incomplete status, an exhaustive index and
  deterministic pages. Never silently omit fields or choose a subset by intent.

### Efficiency and planning

Reuse compact catalogs within the same permission scope. Version them, support
deltas when safe and force a full refresh on schema or permission changes.
Let agents query known tables without a redundant download or raw inspection.
Offer optional pre-execution estimates on engines that support them. Report
unknown when unavailable. Keep estimates separate from execution.

### Validation

Compare against 0.6.0 with the same agent and questions. Include small, wide
and large catalogs, unrelated names, absent declared keys and changing access.
Require complete authorized coverage, no forbidden metadata or sample values,
explicit handling of incomplete responses and correct invalidation. Record
missing-table errors, discovery and sample calls, total calls, accuracy and
actual context tokens when measurable. Aim to preserve 23/23 analytical passes.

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

### Secondary trial — debugging healthcare agent traces

Use a synthetic Langfuse-style export with local DuckDB and MCP. An engineer
already knows the table. Check tool choice, order, failures, nested JSON,
arrays and JSON strings inside arguments. Keep tool names and statuses useful.
Plant identifiers, free text and secrets and test truncation and unsupported
shapes. Compare with manual log cleaning. Document setup and limitations,
including conditional free-text cleaning and PHI mode. Keep raw files outside
agent access. Do not promise anonymity. Defer dedicated LangChain or Langfuse
connectors, dashboards and semantic inference until demand is established.

## Compatibility work

Track [incorrect query results](https://github.com/zichengalexzhao/pseudogate/milestone/3)
and [types and encoding](https://github.com/zichengalexzhao/pseudogate/milestone/4)
separately. Reproduce reports on the current version. Give priority to silent
data loss, extra rows and incorrect amounts. Move a confirmed agent-facing
regression into a patch as soon as it is understood. The feature release can
proceed while unrelated client compatibility work continues.

## 0.7.1 — Shipped

Repeatable detection, database and parameter fixes, clearer refusals and owner-enabled
email domains shipped in 0.7.1.

## 0.8.0 — Shipped · Agent setup and native SQLite

After the owner grants access, an agent should be able to find, install, configure
and verify Gateway, understand the authorized schema and answer a question. Test
whether agents choose this path even when the question never mentions privacy.

### P0 — Setup and querying

- Provide machine-readable setup, connection checks and next steps. Keep credentials
  and access decisions with the owner. Never request secrets in chat.
- Give terminal agents structured results and errors and a persistent session.
  Keep existing MCP clients working. Deliver the complete authorized catalog at
  startup, with exhaustive paging and explicit status when it cannot fit.
- Add a native SQLite file source with read-only execution, keys, tokenization,
  protected values and the same discovery contract. Document unsupported features.

### P1 — Recovery and measurement

- Explain SQL and policy failures with factual retry steps and authorized fields.
  Point to enabled parts where applicable. Preserve the question and policy.
- Reuse versioned catalogs, measure compact updates and invalidate on schema or
  access changes. Avoid repeated discovery and sampling. The owner defines business
  terms and the agent picks tables and joins.
- Compare fresh agents with direct SQL across industries, schemas and engines.
  Measure voluntary choice, installation, connection, first correct protected answer
  in under five minutes, recovery, accuracy, policy checks, calls and actual context
  tokens. Keep the 0.7 validation targets above and report missing measurements.

The [0.8 development evaluation](bench/agent_tasks/README.md#08-development-evaluation)
records initial misses and follow-ups separately. The fresh confirmation reached 22/23
and passed both policies. Redundant calls missed the target. Context metering
and a fresh measurement of the revised discovery guidance remain open.

### P2 — Client coverage

Evaluate Codex, Claude Code, Cursor, Gemini CLI and terminal-only installs by
demand. Defer dedicated trace connectors, dashboards and semantic inference.

## 0.9.0 — Verifiable data protection and agent reliability

Give agents the full authorized catalog. Owners set permissions and business
definitions. Agents pick tables, joins and SQL. Preserve read-only execution
and usable answers when a value must stay protected.

### P0 — Measure what reaches the agent

- Keep the 0.8 exact-match baseline. Audit labels and count partial exposures,
  affected records and failures by category. Measure precision, recall,
  uncertainty, overmasking and analytical utility together.
- Aim for 100% enforcement on explicitly protected columns, zero observed
  partial leaks and at least 99.99% recall **separately** on independent
  structured-field and free-text evaluations. These are goals. Report sample
  size and limitations before making claims.
- Compare policy, schema and value detection, local models and an independent
  inspection of every outgoing data result. Evaluate withholding uncertain
  content and a maximum-protection option alongside standard, strict and PHI.
- Grow toward one million labeled occurrences across independent healthcare,
  finance, commerce, support, logs and multilingual sets. Include sparse
  columns and misleading names. Use synthetic or explicitly authorized data.

### Protection reports and overmasking

Show the agent a compact summary at startup and structured details on demand
through MCP and the CLI. Distinguish configured rules, active transformations,
pending checks and missing inspection. Bind reports to catalog permissions.
Measure non-identifier removal separately in each mode and dataset. Start
from 52.4% in PHI traces and 0.5% in health records. Aim below 5% and 1%
respectively. Preserve diagnosis, order, status, safe error detail and protected
identity relationships. Keep trace IDs protected when measuring utility.

### P1 — Reliability in real investigations

Recheck the shipped catalog reuse and join guidance in fresh paired sessions.
Preserve at least 22/23 analytical answers and both policy checks. Aim for
23/23 with no silent errors, 20% fewer unnecessary calls and 30% fewer actual
context tokens than direct SQL. Instrument the host or mark usage unavailable.
Grow toward 100 questions, 5–5,000 tables and 10–30 turns across industries.
Measure voluntary choice without privacy cues, recovery, session continuity,
cost estimates and invalidation after schema and permission changes.

### P1 — Measure before adopting Rust

Keep Python primary. Profile startup, first protected answer, CPU, elapsed
time and peak memory at 1K, 100K and 1M values. Prototype one measured hot
path with optional Rust bindings. Weigh packaging, install and maintenance
costs against 3× masking throughput, 30% lower end-to-end latency and 40%
lower peak memory. Require MCP compatibility and no SQL or protection
regressions before considering broader migration.

## Later releases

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
