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

Only a reviewer can attest to source accuracy, disclosure checks and qualitative answers. Set review_pass for 1, 2, 16 and 22–25 after comparing the transcript with the rubric. For 25 also confirm unchanged database state with unchanged=true. A missing row stays in the denominator. The JSON report includes no submitted answers. Inspect individual outcomes before accepting totals. A successful process exit only indicates that the report was generated.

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
