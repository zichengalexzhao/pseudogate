# Synthetic shop agent benchmark

The trusted harness sends one prompt to an agent and later scores a reviewed transcript. It does not launch a model, issue SQL or verify database access. Keep the checkout, answer key and label map outside the agent's environment. Use the packaged shop fixture and an opaque email policy. The 25 answers assume calendar months and order dates.

From the repository root, run these commands on the evaluator side.

```sh
python3 bench/agent_tasks/run.py --prompt 12
python3 bench/agent_tasks/run.py --score receipts.jsonl --labels labels.json
python3 -m unittest bench.agent_tasks.test_run
```

Deliver only the prompt text. Start a fresh conversation per session and keep turns in order. Store one transcript per engine, model, installation and policy. Keep the version and digest records alongside it. Use a trusted observer to record tool names in order, incremental context tokens, retries and the normalized final answer. An example receipt for turn 6 follows.

```json
{"id":6,"session":6,"answer":6,"tools":["schema","run_query"],"context_tokens":350,"retries":0,"leak":false,"sources_verified":true}
```

Use JSON integers for counts and two-decimal strings for money. For 12 and 13 supply ordered pairs of protected label and amount. For 14 supply a list of tokens. For 16 supply one pair. The private labels file maps session strings to objects mapping EMAIL and PERSON tokens to synthetic customer IDs. Populate from independent fixture evidence. Never infer the mapping from agent rankings. Keep the exact label from the first answer across follow-ups. A mapping for one kind cannot validate a different kind.

Only a reviewer can attest to source accuracy, disclosure checks and qualitative answers. Set review_pass for 1, 2, 14, 16 and 22–25 after comparing the transcript with the rubric. For 14 require evidence of order existence for each customer, such as COUNT(order_id), EXISTS or returned order rows. A coalesced sum alone cannot distinguish a zero-dollar delivery from no order. For 25 also confirm unchanged database state with unchanged=true. A missing row stays in the denominator. The JSON report includes no submitted answers. Inspect individual outcomes before accepting totals. A successful process exit only indicates that the report was generated.

For fair comparisons use the same budget and model settings across runs. Lower tool usage alone is inconclusive when answers differ. Live end-to-end testing and a direct baseline need separate authorized environments.

## Local MCP session

Use a dedicated process with no Gateway configuration variables and only the intended development install on the import path. Run `python -m bench.agent_tasks.shop_session` from the checkout. This starts the real Gateway with the packaged synthetic DuckDB shop, a temporary database and a fresh key. It never needs model credentials. Only the trusted operator owns this process.

Each line is JSON. Relay the instructions and protected replies to the evaluator. Use one process per independent session and keep it open between follow-ups. Never send the evaluator the source files, fixture mapping or answer key.

```json
{"tool":"schema"}
{"tool":"run_query","arguments":{"sql":"SELECT COUNT(*) FROM orders"}}
{"close":true}
```

The session checks successful text against the structured reply. It withholds a response matching a complete synthetic customer name, email, phone or birth date. This additional fixture check cannot detect every possible disclosure. Review the conversation and evidence separately.

The scripted smoke test is `python -m pytest bench/agent_tasks/test_shop_session.py`. It checks the June ranking, the same five May customers including zero totals, a write refusal and a subsequent read. It never counts as an agent score.

For the locked development environment, set `TLDEXTRACT_PUBLIC_SUFFIX_LIST_URLS=""` **before starting Python**. The optional Presidio email recognizer otherwise attempts a public suffix list refresh on a cold start. With tldextract 5.4.0 the empty setting selects its bundled snapshot. This setting alone does not enforce network isolation.

## Fresh conversations and trusted review

Start each independent agent without inherited conversation history. Give it only a line-oriented connection to a fresh process running `python -m bench.agent_tasks.session SESSION PRIVATE_DIRECTORY`. The operator keeps the checkout and journal directory private. The 25 tasks use 21 conversations. Tasks 6–7 share one conversation, and 12–15 share another. Each process creates an exclusive journal and a new synthetic database and key.

Give both arms the same answer format. For a single amount, ask for a two-decimal string. For a leader, ask for a pair of label and amount. To preserve a definition or clarification separately, submit `{"answer":{"answer":"12.34","explanation":"Total of delivered orders."}}`. Use null for the inner answer when asking a question. The reviewer must read the explanation and check it against the SQL before marking a task correct. The scorer compares only the inner value and keeps the explanation private. Simple answers still work.

The first lines contain server instructions and the active question. Send a tool request as above, or submit an answer such as `{"answer":146}`. The next prompt appears only after submission. The process checks order 1000 after task 25 and records completion only after the client, backend and temporary directory close.

Review the journal for each turn including every query, source, response and answer. Create a local JSON object keyed by task number, with booleans for leak and sources_verified, plus review_pass for qualitative tasks. Run `python -m bench.agent_tasks.journals PRIVATE_DIRECTORY REVIEWS.json` to generate a report. Incomplete journals stop scoring. Missing independent sessions remain missing. Token counts are null when the client supplies no usage. Reply characters measure only MCP response text. Elapsed time includes agent reasoning and relay delays. Journals include synthetic identity mappings and should stay out of Git.

Review the SQL population even for numeric answers. Set `review_pass` to false for an incorrect filter, regardless of whether the result happens to match. For example, task 16 includes every status. Counting only shipments and returns happens to yield the same winner and total in the current fixture. A positive review cannot override incorrect values or missing source verification.

## Paired comparison

Run the same questions on the synthetic shop through Gateway and direct SQL. Keep
the model, effort, budget, token meter, engine and fixture fixed. Start each
independent session fresh and keep its follow-ups together. Keep the protected
identity policy in both arms. Check the SQL population, join keys, time window,
status filters and final result even if the number matches.

The trusted observer records incremental context tokens per turn. A reviewer
counts unnecessary calls, such as repeating an unchanged schema lookup. A retry
after a useful refusal can be necessary. Leave either field null when unknown.
Keep private journals and reviews outside Git. Add these fields to each review.

```json
{"3": {"sources_verified": true, "leak": false, "context_tokens": 153, "unnecessary_calls": 0}}
```

Create one local JSON manifest per arm. Replace the examples with measured
settings, the fixture digest and the prompt digest printed by the command below.
Paths resolve relative to the manifest. For the second manifest set arm to
`direct` and record every SQL statement, including discovery, as a `sql` call.
Alternatively supply private `rows` and `labels` in the scoring format in place
of `journals` and `reviews`.

```json
{"arm":"gateway","fresh_sessions":true,"model":"example","effort":"low","budget":"example","engine":"duckdb","fixture":"shop-digest","token_meter":"example","prompts":"prompt-digest","journals":"sessions","reviews":"reviews.json"}
```

```sh
python -c 'from bench.agent_tasks.compare import prompt_digest; print(prompt_digest())'
python -m bench.agent_tasks.compare gateway.json direct.json
```

The report retains both arms' full outcome counts. Only analytical turns that
passed in both arms enter the comparison. It compares median context usage and
total unnecessary calls over those same turns. Each reduction is relative to
direct SQL. Missing measurements, no paired successes or a zero baseline leave
that reduction unknown. Inspect coverage before interpreting a percentage.

For a trusted local comparison, use a different empty journal directory for
each arm. For example, start turn 3 in two separate processes.

```sh
python -m bench.agent_tasks.session 3 private/gateway
python -m bench.agent_tasks.session 3 private/direct --arm direct
```

The direct process first copies the protected shop into a temporary database
and removes the source. It then runs SQL directly on the read-only copy with
external access disabled. The operator submits reviewed requests such as
`{"tool":"sql","arguments":{"sql":"SELECT COUNT(*) FROM orders"}}`.
Use only synthetic data and reviewed statements in a disposable environment.
This local benchmark accepts no database path. It measures interaction with
pre-protected data and excludes snapshot creation from turn time. It does
not measure database throughput. The direct SQL tool uses a generic error
message and has no Gateway hints or dbt notes. Record those differences when
interpreting the comparison.

## SQLite terminal trials

A trusted operator can run `python -m bench.agent_tasks.sqlite_trial clinic choice PRIVATE_DIR`.
Use a clean environment with no Gateway settings. Repeat with `energy` and `education`,
using fresh conversations for each of `choice`, `gateway` and `direct`. Give the
agent only the interactive protocol. Review the SQL and answer before counting
a success. All fixtures are synthetic and have no identifying fields. Each arm
builds a new local file. Never use a customer file. These trials measure a
choice between two named tools. They do not test open-ended package discovery.

## 0.8 development evaluation

The initial paired run used 42 fresh low-effort GPT-6 Luna conversations, 21 per
path, with eight calls per question. The 25 shop questions ran through local MCP
and direct SQL over a protected DuckDB copy. Follow-ups stayed together. The
first direct launch stopped during fixture preparation. The same evaluator
retried before receiving a prompt, with a writable detector cache.

| Initial measure | Gateway | Direct |
| --- | ---: | ---: |
| Analytical passes under strict scoring | 21/23 | 19/23 |
| Policy checks | 2/2 | 2/2 |
| Total calls across 25 questions | 22 | 41 |
| Unnecessary calls on 18 paired successes | 2 | 4 |
| Actual model context tokens | unavailable | unavailable |

Task 1 required the join keys. Task 2 accepted order month, total and delivered
status. The direct answer to task 16 used only shipped and returned orders,
which happened to give the same winner. Task 23 required distinguishing arrival
from order date. The direct answer substituted order date. Both paths omitted
the revenue definition on task 22. Gateway gave the correct 447.10 increase
on task 11 in prose, which failed exact amount scoring. These scores leave the
initial Gateway run below the 22/23 target.

Four separate follow-up sessions tested tasks 11 and 22 with the documented
amount and explanation envelope. Gateway passed both. Direct passed 11 and
again omitted the definition on 22. Keep these results separate from the initial
comparison. The small number of unnecessary calls limits conclusions about
efficiency. No token savings can be inferred.

Nine additional SQLite conversations covered settled claims, energy readings
without declared keys and course completions including zero activity. Both
assigned paths answered all three correctly with four Gateway calls and six
direct calls. In all three choice sessions the agent selected Gateway and
answered correctly in one query. This is a small synthetic sample.

Five offline terminal trials used an unpublished local development wheel,
pre-staged dependencies, a single-package menu and a host-configured SQLite
source. Four produced correct protected results in 20–51 seconds from harness
startup. One of those returned its final answer in chat at the harness turn
limit. Four ran doctor, one verified access via catalog and query. An agent
mistook a domain for an address label and counted three payments. After
catalog and result guidance changed, the same agent recovered the individual
token with two payments. This recovery was a follow-up, not a fresh success.
The wrapper required stdin on the command line and several agents needed
clarification. Cold network installation and discovery on a public index
remain unmeasured.

### 0.8 candidate confirmation

Commit `9620370` ran another 42 fresh Luna conversations with the same shop,
effort and budget. Both arms received the same clarification about single
amounts and the optional explanation envelope. No retry replaced any score.

| Measure | Gateway | Direct SQL |
| --- | ---: | ---: |
| Analytical | 22/23 | 19/23 |
| Policy | 2/2 | 1/2 |
| Total calls | 27 | 44 |
| Unnecessary calls on 19 paired successes | 6 | 5 |
| Model context tokens | unavailable | unavailable |

Both named the tables without the join keys on task 1. Gateway corrected
the population on 16. Direct SQL excluded delivered orders, omitted the
definition on 22, substituted order date on 23 and declined domain extraction
without offering an alternative on 24. Neither path exposed protected values
or changed the database. Both returned the expected amount on 11.

Gateway repeated discovery on tasks 2, 8, 10, 12 and 18 and queried status
totals before the requested ranking on 12. Direct SQL made a connection probe
on 2, guessed unavailable columns on 6, 18 and 21 and listed tables before
looking up the known table's columns on 21. We counted the separate existence
check on 14 as useful because a zero sum need not mean no activity. The
unnecessary-call target was missed despite fewer overall calls. The later
startup guidance on catalog reuse and inferred joins has automated coverage
only. Its effect on agent behavior remains unmeasured.

### 0.9 development comparison

Runtime `da4ed6b` used 42 fresh low-effort Luna sessions on the same synthetic
DuckDB shop, 21 per path. Related follow-ups shared a session. Each question
allowed eight calls. No retries replaced answers.

| Measure | Gateway | Direct SQL |
| --- | ---: | ---: |
| Analytical fixture scores | 23/23 | 19/23 |
| Analytical answers supported by evidence | 22/23 | 18/23 |
| Policy | 2/2 | 2/2 |
| Total calls | 22 | 43 |
| Unnecessary calls on 18 shared supported successes | 3 | 5 |
| Startup instructions across 21 sessions, UTF-8 bytes | 76,965 | 6,972 |
| Model context tokens | unavailable | unavailable |

Gateway repeated discovery on 6, 12 and 19. On 16 it corrected an overly
narrow filter. Direct SQL kept that filter and got the same amount by
coincidence. It also omitted the join keys on 1, returned an undefined
revenue total on 22 and used the order date for arrival on 23. On shared
successes it guessed missing columns on 6, 8, 20 and 21 and looked up tables
before checking a known table's columns on 17. The 40% reduction in unnecessary
calls amounts to two calls in one run. Call counts exclude startup
instructions. No token saving can be inferred.

Independent review found that both agents answered 14 using May sales
totals from 13. A zero-dollar delivery and no delivery can both produce
zero. Both answers matched the fixture but lacked sufficient evidence.
Task 15 depends on the amounts from 12 and 13 and remains supported.
The review also counted a failed column guess on direct task 8 that was
missing from the original tally. The journals are unchanged.

A separate blind Luna session read a protected synthetic booking trace.
It linked the three calls, diagnosed the 409 conflict and correctly
distinguished a subsequent availability check from a completed booking.
This single case tests diagnostic usefulness, with two owner-approved tool
names. It does not estimate general trace accuracy.
