# PHI accuracy bench

The bench measures free-text cleaning, and PHI mode when asked, against the 18 identifier
kinds that the HIPAA Safe Harbor method lists in 45 CFR 164.514(b)(2)(i)(A)-(R). For each kind it reports:

- how many identifiers the cleaning leaves raw in text and JSON, as a rate with a 95% Wilson
  interval;
- how many other letters and digits it removes, which is text a reader loses for nothing;
- how long it takes per 1,000 characters of text.

```sh
uv sync
uv run python -m bench.phi
```

The run prints a markdown report and writes it, with the same numbers as JSON, to
`bench-results/phi-bench.md` and `bench-results/phi-bench.json`. git ignores
`bench-results/`. The first run downloads a 151 MB file into the user cache folder:
`~/Library/Caches/pseudogate-bench` on macOS, `%LOCALAPPDATA%\pseudogate-bench` on Windows,
and `$XDG_CACHE_HOME/pseudogate-bench` or `~/.cache/pseudogate-bench` elsewhere. Pass
`--cache` to use another folder. A full run takes about two minutes on a laptop.

PHI mode is a separate system, `phi`, and needs the phi extra. Its run loads a 44M-parameter
model on the CPU, takes about two minutes more and needs about 6 GB of memory. Its ceiling is
`bench/phi/phi-ceiling.json`:

```sh
uv sync --extra phi
uv run python -m bench.phi --systems phi --baseline bench/phi/phi-ceiling.json
```

| Option | Default | What it does |
| --- | --- | --- |
| `--sets` | `nemotron traces` | the data sets to run |
| `--systems` | `none pseudogate presidio-all` | the systems to measure; add `phi` to measure PHI mode (needs `pip install 'pseudogate[phi]'`) |
| `--records` | 1000 | Nemotron-PII records to read |
| `--traces` | 200 | made-up traces to generate |
| `--seed` | 20261221 | the seed for the record sample and the traces |
| `--out` | `bench-results` | the folder for the reports |
| `--baseline FILE` | | exit 1 when a listed system leaves more identifiers raw than `FILE` allows |
| `--write-baseline FILE` | | write this run's counts to `FILE` |

## The data

Every value the bench reads is public synthetic data or made up. No real record is used.

### Nemotron-PII health records

[Nemotron-PII](https://huggingface.co/datasets/nvidia/Nemotron-PII) by NVIDIA is synthetic
data, licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The bench
downloads the test split at one pinned revision, checks the file's SHA-256 and reads it as
it is. The repository never holds a copy, and nothing in the file is changed.

The bench takes the US records in the Health and Healthcare Providers domains, orders them
by `uid`, shuffles them with the seed, and keeps the first 1,000. Each labeled span counts
as one identifier, so a name labeled twice counts twice. The labels map to kinds as follows:

| Kind | Nemotron-PII labels |
| --- | --- |
| A. Names | `first_name`, `last_name`, `company_name` |
| B. Places smaller than a state | `street_address`, `city`, `county`, `postcode`, `coordinate` |
| C. Dates (not year) and ages over 89 | `date_of_birth`, `date`, `date_time`, and `age` when it is over 89 |
| D. Phone numbers | `phone_number` |
| E. Fax numbers | `fax_number` |
| F. Email addresses | `email` |
| G. Social Security numbers | `ssn` |
| H. Medical record numbers | `medical_record_number` |
| I. Health plan beneficiary numbers | `health_plan_beneficiary_number` |
| J. Account numbers | `account_number`, `credit_debit_card` |
| K. Certificate and license numbers | `certificate_license_number` |
| L. Vehicle identifiers and plates | `license_plate`, `vehicle_identifier` |
| M. Device identifiers and serial numbers | `device_identifier`, `mac_address` |
| N. Web addresses (URLs) | `url` |
| O. IP addresses | `ipv4`, `ipv6` |
| P. Biometric identifiers | `biometric_identifier` |
| Q. Full-face photos and comparable images | none |
| R. Other unique numbers and codes | `national_id`, `tax_id`, `employee_id`, `customer_id`, `unique_id`, `user_name` |

`company_name` counts as a name because the rule lists the identifiers of a person's
employers, and HHS's guidance names employers' names among those to remove. A label cannot
tell an employer from another company, so every company name counts. Other labels, such as
`state`, `gender`, `occupation`, `cvv` and `password`, are not counted.

### Made-up agent traces

`bench/phi/traces.py` writes traces from the seed, in four shapes taken in turn. Each trace
is one made-up patient's conversation with a clinic's scheduling assistant, which calls a
`lookup_patient` tool and answers.

| Shape | Tables | How the text is stored |
| --- | --- | --- |
| `langchain` | `langchain_conversations` | a JSON list of langchain-core `messages_to_dict` entries; the AI message's tool call carries its arguments as a JSON string |
| `langgraph` | `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` | the rows langgraph-checkpoint-postgres 3.x writes for one run of a three-node graph: JSONB checkpoints and metadata, and messages as msgpack in BYTEA |
| `langfuse` | `langfuse_observations` | observations whose `input` and `output` are strings holding JSON |
| `note` | `clinical_notes` | clinical-style notes as plain text |

Tables keep their source's column names. DuckDB holds them, so JSONB is a JSON column written
with JSONB's key order, and BYTEA is a BLOB.

Every trace plants identifiers of all 18 kinds, among them a small face drawn as a base64
PNG for kind Q. Names come from lists in the file, with some letters outside ASCII so the
JSON-escaped forms are exercised. Phone and fax numbers use the 555-0100 to 555-0199 range
set aside for fiction, email addresses and web addresses use the `example` domains, and IP
addresses come from the documentation and private ranges. Any other match with a real person
or number is chance. A trace whose planted values also stand somewhere else in it is drawn
again, so a finder that removes every planted value leaves nothing behind.

## How a reply is scored

The bench writes both sets into a DuckDB file in a temporary folder and starts pseudogate's
gateway on it with `clean_free_text: true` and `detect: off`, so free-text cleaning is the
only thing that changes a value. The `phi` system starts a second gateway in PHI mode, also
with `detect: off`, whose fakes are drawn from the seed so a run can be repeated. It reads each table whole, in order, through the gateway's
query path, and scores each cell as the cleaner returns it. The reply the agent sees shows at
most 200 characters per cell; the bench scores whole cells, because an agent can read the
rest of a cell with `substr`, which in PHI mode cuts a piece from the cleaned cell.

- **Left raw.** An identifier leaks when its exact text, or its JSON-escaped form, is still in
  any cell of the reply for its record or trace. The escaped forms cover JSON inside JSON, such
  as tool-call arguments, with and without `\uXXXX` escapes. A bytes cell is searched for the
  UTF-8 bytes of each form.
- **Additional screening.** After checking exact matches, the bench applies
  Unicode NFKC normalization and case folding. It flags the full sequence
  of at least four letters or digits ignoring punctuation and spacing, then
  checks for a shared contiguous run of four letters or digits. The first
  match wins per label. Short unmatched labels without such a run are
  counted separately. JSON keys and values are checked separately. Shared
  words, years and accidental matches can raise flags. Shorter fragments,
  encoding changes and split values can escape this screen. Review flags
  before interpreting them as exposures. The existing baseline gate uses
  exact matches only. For records with annotated spans, the report also
  counts labels where every matching four-character sequence occurs outside
  those spans in the source. These ambiguous matches stay in the total.
  Traces have no span offsets and skip this comparison.
- **Coverage.** The JSON report includes per-kind label counts, records
  with any match, Wilson intervals, source mismatches and annotation span
  disagreements. One record may have multiple match types. The JSON
  word-aligned character precision estimates the share of all removed
  letters and digits inside labels. Recall estimates the share of labeled
  letters and digits removed. Both are undefined for empty denominators.
  A changed word counts as entirely removed, so these measures alone cannot
  establish complete masking.
- **Other letters and digits removed.** The bench aligns each stored text cell with its reply
  word by word and counts the letters and digits that are gone. Text holding JSON is read as
  its string values, so JSON written again with other spacing or escapes does not count as
  removed. A character belongs to an identifier when it lies inside a labeled span or inside
  any occurrence of an identifier's text in the same cell. Bytes cells are left out.
- **Time.** Seconds spent in the cleaner, per 1,000 characters of text cells. Bytes cells are
  not counted, because the cleaner does not read them. The time comes from one run on one
  machine, so compare it only within a report.

The systems are:

- `none`: no cleaning. Every identifier the oracle can find is left raw, which shows the oracle
  finds them. Two Nemotron-PII labels spell a name differently from the text (`Mckeown` for
  `McKeown`), so no reply can hold them, and `none` leaves 6,141 of the 6,143 raw.
- `pseudogate`: pseudogate's free-text cleaning as it ships.
- `presidio-all`: a reference that runs Presidio with every recognizer pseudogate loads, keeps
  every entity at score 0.35 or more, walks JSON as pseudogate does, and replaces each span
  with `[X]`.
- `phi`: PHI mode with the phi extra: the pinned OpenMed model, Presidio's pattern recognizers,
  and the code, name field, date and age rules, with each find replaced by a made-up value. It
  is measured only when asked for.

## The baseline

`bench/phi/baseline.json` holds how many identifiers pseudogate left raw on each set, with
what the set was. `--baseline bench/phi/baseline.json` makes the run exit 1 when pseudogate
leaves more raw than that, or when the set differs from the baseline's.
`bench/phi/phi-ceiling.json` does the same for the `phi` system: no more raw than its counts
on the Nemotron-PII records, and none on the made-up traces.

The `phi` system has 44 of 6,143 exact label matches on the Nemotron-PII records and 0 of 6,002
on the synthetic traces. Seven are standalone years. Two are facility areas
labeled as cities. The remaining 35 include titles, headings, placeholders,
durations and a substring. The previous score of 45 included an ambiguous
residence labeled as a city. PHI now removes that location. Other alphanumeric
loss fell from 2,405 to 2,398 of 429,466 overall, including a tradeoff. Restoring
three missing-name markers recovered 29 characters. The conservative rule
removed 22 characters across two unqualified residences labeled as states.
The second sample recovered nine characters from one missing-name marker. See [the additional trace checks](phi/README.md).
Exact matches and partial exposures require separate review.

The `phi-bench` workflow runs the bench against the baseline, and the `phi` system against its
ceiling, on pull requests that change the finder code (`src/pseudogate/freetext.py`,
`src/pseudogate/chatnames.py`, `src/pseudogate/phitext.py`, `src/pseudogate/phi.py`,
`src/pseudogate/fakes.py`), the bench, `pyproject.toml` or `uv.lock`, where the models are pinned. The release workflow runs it before
it builds, so a release may not leave more identifiers raw. It can also be run by hand from
the Actions tab. Each run keeps the reports as an artifact and adds the markdown to the job
summary.

When a change leaves fewer identifiers raw, the run says so. Write the new counts with
`--write-baseline bench/phi/baseline.json`, or `--systems phi --write-baseline
bench/phi/phi-ceiling.json` for PHI mode, in the same change, so later changes keep the gain.
A change to the set, such as a new generator template, also needs a new baseline in the same
change. A new finder module needs adding to the workflow's paths.

## What the numbers do not say

- The `pseudogate` system is free-text cleaning, which runs outside PHI mode. The `phi`
  system is PHI mode's text cleaning with the phi extra; without the extra, PHI mode withholds
  text and JSON cells.
- A leak is a plain text match, so in one way the rate is an upper bound: an identifier counts
  as left raw when its text appears anywhere in its record's reply, even inside other text.
  Short values, such as a first name that is also a common word, can count as left raw when a
  finder did remove the labeled span. A made-up value can also share a word with the value it
  replaced, such as a common first name, which then counts as left raw.
- In another way the rate is a lower bound: an identifier counts as removed when any part of
  it is changed, so a street address whose house number alone was replaced counts as removed.
- Nemotron-PII's labels come from the same process that made the text. A missed label is not
  counted, and seven `date` labels are years alone, which Safe Harbor lets a data set keep;
  the bench counts them as kind C.
- The traces come from one conversation pattern and fixed sentences. A finder tuned to them
  can score well without doing well on other text. Identifiers in one trace repeat across its
  rows, so they are not independent, and the intervals are narrower than the data supports.
- Column-level detection is off. Columns that pseudogate tokenizes by name or by value, such as
  a date-of-birth column, are not measured here.
- Kind P is represented by biometric template IDs and kind Q by base64 pictures. The bench
  checks whether that text is left, not whether a picture shows a face.

### Structured protection check

Run `uv run python -m bench.phi.structured` for a separate owner-policy check.
It creates temporary DuckDB and SQLite shops with automatic detection off.
Each session receives the authorized catalog, 1,000 rows and an aggregate.
A separate reference checks every expected token, including five sparse
non-ASCII labels under a misleading column name. It checks nulls, order,
distinct counts and public totals, then searches the decoded replies for
the planted values. A mismatch fails the run. Only counts go to stdout.

This tests explicit marks in two synthetic terminal sessions. It does not
measure automatic detection recall or establish coverage of other clients,
policies, SQL shapes or engines. The same data runs on both engines.

### Trace diagnosis and overmasking

CI compares each held system and dataset against both the exact-match
ceiling and the count of unrelated letters and digits removed. Preserve
both gates. Review changes to the underlying labels and fixtures separately.
The historical character metric counts removal of unlabeled trace IDs,
versions and image bytes in text, even when removal is intentional.

Run `uv run --extra phi python -m bench.phi.trace_utility` to check a synthetic
booking conflict and a service failure across two interleaved identities
through DuckDB and a real JSON session. This expanded CI fixture
explicitly lists two safe tool names. It checks argument names, tool order,
statuses, error details, pseudonym continuity and the absence of planted
identifiers. It does not change the original trace fixture or its scores.

#### 0.9 development measurements

The same synthetic inputs ran before and after the changes. The standard
run isolates the free-text cleaner with column detection disabled.

| Mode and dataset | Exact labels found before → after | Other letters and digits removed before → after |
| --- | ---: | ---: |
| Standard health | 2,142 → 1,920 of 6,143 | 3,394 → 3,380 of 429,466 |
| Standard traces | 4,386 → 4,248 of 6,002 | 11,803 → 11,791 of 419,811 |
| PHI health | 45 → 45 of 6,143 | 2,380 → 2,405 of 429,466 |
| PHI traces | 0 → 0 of 6,002 | 220,107 → 204,012 of 419,811 |

Four health table timestamps retained a clock after the date changed.
Protecting both parts fixes those cases without changing the exact count.
Year retention, ambiguous annotations and incidental matches need separate
review. Of 1,545 possible PHI health fragments, 406 had all matching pieces
also outside annotated spans. Nine additional possible reformattings remain
flagged. These are screening counts, not confirmed disclosure counts.

A disjoint sample from the same sources used 200 health records and 50
traces. A replacement IP contained the original IP as a prefix. This led
to a fix, so the following numbers are a recheck on that sample. PHI exact
matches were 4 of 1,261 health labels and 0 of 1,508 trace labels.
Other character removal was 553 of 86,472 and 52,709 of 106,697 respectively.
Trace removal remains far above the 5% goal. Do not restore identifiers to
improve this metric.

Review of the 45 exact PHI matches found 33 date-category labels (seven
years plus headings, placeholders and relative times), nine name labels
(seven titles, a placeholder and a two-letter string in an unrelated word)
and three place labels (two generic room descriptions and an ambiguous
city/state name). The counts retain all of these. Span review also found a
generic organization suffix and part of a field heading. This review does
not resolve every possible fragment in the output.

After the fixes, a fresh draw with seed 20270112 excluded health text from
the pinned set, the first 160-record sample and the earlier 3,000-record
candidate pool. It used 200 records and 50 newly generated traces. PHI
matched 7 of 1,264 health labels (three headings, two missing-value markers,
one age band and a substring of a year) and 0 of 1,491 trace labels.
It removed 480 of 90,497 other health characters and 52,552 of 106,565 trace
characters. Standard matched 415 and 1,072 labels and removed 561 and
1,760 other characters respectively. Both samples use the same generators
as the original benchmark. Independent cross-domain validation is still due.

### Where trace content changes

Run the optional comparison with the PHI extra installed.

```sh
uv run --extra phi python -m bench.phi --sets traces --systems phi phi-tools --out bench-results/traces
uv run --extra phi python -m bench.phi --sets traces --systems phi phi-tools --seed 20270112 --traces 50 --out bench-results/traces-50
```

The two paths differ only in the second path's explicit owner approval for
`lookup_patient` in tool slots. Neither makes the standalone observation
name column public. The experiment changes no Gateway default.

**Historical measure.** The pinned full PHI run removed 204,012 of 419,811
non-label letters and digits (48.6%). Replaying its stored replies assigns
183,162 removed characters to link candidates, 4,500 to approved content and
16,350 to unknown content. This uses complete dotted channel versions,
including their random suffixes. The metric counts letters and digits lost
through word alignment, including intentional pseudonymization. Keep running
the full benchmark for the baseline. With traces alone, the seeded stand-in
stream starts without the preceding health records. We measured 204,454
removed by default and 201,204 with the tool approved. On the 50-trace
sample these counts were 52,552 and 51,733 of 106,565.

**Approved-content measure.** The fixture vocabulary in `phi/attribution.py`
labels source leaves before comparing replies. Planted labels take precedence.
IDs and version strings are candidates for consistent replacement. Literal
protocol keys, roles, channel names, note types and selected tool metadata
are useful in these fixtures. Other text, including bodies and argument
values, stays unknown unless labeled. These are benchmark annotations only.
A changed or missing approved leaf loses all its alphanumeric characters.
Match at the same parsed path and array position, including serialized JSON.
Dynamic path segments are grouped under `*` in the JSON report. Binary cells
are outside both character metrics. Word alignment and exact leaf comparison
can disagree, so use the `_removed` counters to reconcile historical totals.

| Family | Approved characters | Default changed | Tool approved, changed |
| --- | ---: | ---: | ---: |
| LangChain | 26,750 | 1,950 (7.29%) | 0 |
| LangGraph | 52,400 | 0 | 0 |
| Langfuse | 16,300 | 2,550 (15.64%) | 1,250 (7.67%) |
| Clinical notes | 754 | 0 | 0 |
| Overall | 96,204 | 4,500 (4.68%) | 1,250 (1.30%) |

The 50-trace sample from the same generator gave 1,119 and 300 changes
out of 24,681 approved characters. Langfuse again lost 7.67% with approval.
The remaining paths were `langfuse_observations.name` and `.type`. The goal
of less than 5% in **every** family remains open. The small approved portion
of clinical notes says little about the usefulness of their bodies.

Both paths had zero exact planted matches in both samples. Possible four-character
fragments still need review (1,944 and 1,943 on 200 traces, 461 each on 50).
The separate five-event diagnosis fixture checks order, errors and two
protected identities. Neither fixture establishes independent generalization.
For each family CI holds the approved denominator, change ceiling, distinct
link count, raw same-path link ceiling and unique replacement floor. A unique
replacement means one nonempty changed value at all corresponding paths
without collisions in that family. This does not establish opacity, detect
every partial exposure or prove ordering semantics.

### Default PHI comparison with the broader operational measure

The independent review expanded the retrospective source annotations to
include all fixed JSON keys and generated workflow paths. These use the
same exact path and whole-leaf rule as the narrower measure. The original
scorer at `f866c1a`, the pre-change manifest and both fixture digests were
held fixed. Neither arm enabled public tool names. The acceptance rule
is strictly `20 * lost < operational` separately in each family and sample.

| Family | Pinned 200, before → after | Second 50, before → after | Result |
| --- | ---: | ---: | --- |
| LangChain | 2,750 → 1,950 of 33,650 | 715 → 507 of 8,749 | Miss |
| LangGraph | 3,700 → 0 of 61,850 | 962 → 0 of 16,081 | Pass |
| Langfuse | 5,950 → 2,550 of 33,200 | 1,428 → 612 of 7,968 | Miss |
| Note metadata | 0 → 0 of 754 | 0 → 0 of 190 | Pass |

The largest remaining losses are tool names and observation labels.
They remain protected under the default policy. The separate approved
tool experiment above cannot substitute for a default pass.
The historical full-run metric changed from 204,012 to 197,294 of
419,811 and from 52,552 to 50,878 of 106,565 on the second sample.
The narrow score stayed at 4,500 of 96,204 and 1,119 of 24,681.
Planted exact trace matches stayed at zero. The new replies still
flagged 1,948 and 457 possible fragments respectively. Shared words and
digits in generated replacements require review.

There were 851 repeated links and 550 singletons on the pinned set.
The second sample had 220 repeated links and 139 singletons. No split,
same-family collision or replacement equal to a source link was observed
in the replay. The selected diagnostic phrase probe still lost 81 of
20,338 characters and 21 of 4,971. It has no LangGraph denominator.
Binary cells (600 and 156) are outside these character measures. Clinical
note metadata covers only the note type. These results do not establish
general note quality or protection on other sources.

### Recognized operational labels by default

The preceding sections describe earlier revisions. This comparison uses the
same frozen manifest, scorer, inputs and thresholds as the broader operational
measure. The starting commit is `10bbd20`. Both arms used the default PHI
configuration. Neither configured an owner list. The earlier `phi-tools`
experiment is separate.

| Family | Pinned 200, before → after | Second 50, before → after |
| --- | ---: | ---: |
| LangChain | 1,950 → 0 of 33,650 | 507 → 0 of 8,749 |
| LangGraph | 0 → 0 of 61,850 | 0 → 0 of 16,081 |
| Langfuse | 2,550 → 0 of 33,200 | 612 → 0 of 7,968 |
| Note metadata | 0 → 0 of 754 | 0 → 0 of 190 |

All eight comparisons pass the strict per-family test on this generator.
The narrow metric also fell to zero of 96,204 and 24,681. These operational
subsets exclude unclassified text, most note content and binary cells.
The original metric fell from 197,294 to 192,794 of 419,811 and from 50,878
to 49,759 of 106,565. The selected diagnostic spans still lost 81 of 20,338
and 21 of 4,971 characters. These measurements answer different questions.

No exact planted trace match appeared in either run. Possible fragments
rose from 1,948 to 1,955 on the pinned sample and from 457 to 458 on the
second sample. A separate screen compared four-character runs at each
changed leaf against all labels in its trace. Most newly matching runs
occurred in a generic tool label containing the word patient. Other matches
occurred in generated stand-ins. Seven-digit phone or fax suffix overlaps
remained at 19 and 2 in the respective samples. The synthetic phone ranges
overlap. No nine- or ten-digit matches appeared in that screen.
No new confirmed exposure or link split was identified. This review cannot
rule out partial disclosures on other inputs.

Run `uv run --extra phi python -m bench.phi.trace_mixed` for a separate
retry sequence under default and restricted policies. It checks event
multiplicity, order, errors, protected argument shapes, two patient
identities, distinct phone suffixes and mixed-sensitive tool names.
The booking test still uses an explicit owner list. These are synthetic
functional checks. The earlier Luna diagnosis used the earlier fixture.

### Multilingual notices and protected contact slots

With the PHI extra installed, run these synthetic terminal checks.

```sh
uv run --extra phi python -m bench.phi.notices
uv run --extra phi python -m bench.phi.notice_integrity
uv run --extra phi python -m bench.phi.contact_log
```

The original six templates vary contacts 25 times each. Their safe controls
repeat six strings. Standard mode previously lost 50 of 150 status phrases
and 24 of 250 designated labels in contact rows. It lost 25 phrases and 75
labels in controls. Both modes now preserve those phrases and labels. This
literal check includes a separate three-row supplement.

The integrity check requires the entire message, field order, expected alias
types, repeated and distinct identities within a session and exact missing
markers. It also screens for source name words, mailboxes, local parts, phone
numbers and seven-digit suffixes. A structurally failed row fails the gate
even when its alias continuity cannot be assessed. The inputs use English,
French, German, Spanish, Italian, Portuguese, Dutch, Chinese and Japanese
text with synthetic contacts. The name cases use Latin letters. Additional
unit tests cover names in East Asian scripts.

The independent five-template review set exposed a Japanese name in standard
mode on five of six rows, including repeated inputs. Two retained the full
name and three retained the given name. The sixth lost the whole notice.
Inspection returned `no-match`. The new tests check the actual output.
After fixes, those 30 rows pass in both modes and are now regression inputs.
Another five combinations with two different names, crossed contacts and
absences passed on first use in both modes (40 rows each). The full integrity
gate includes 266 bodies and 266 controls per mode. Repeated combinations do
not establish language-wide recall. Unknown formats still depend on the
configured text finder. These tests measure returned data, not agent accuracy.

### Checkpoint version and mailbox changes

Across the same two PHI samples the complete operational measure remains
zero lost in each family. The original loss measure rose to 194,904/419,811
and 49,983/106,565. Of the increases of 2,110 and 224, checkpoint versions
account for 1,650 and 429. The remaining net changes are +460 and −205.
After removing tracked stand-ins, other tables matched the prior replies.
The cleaner now masks each complete 32-digit counter with its dotted suffix
as a single identifier. This also applies to matching scalar text outside
checkpoint tables. The opaque alias preserves equality, not numerical order.

The samples had zero exact planted trace matches and 1,941 and 454 possible
fragment matches respectively. Intermediate revisions produced exact
five-digit matches inside generated aliases. They remain in the comparison
history. Checks at matching output paths found 648 and 138 newly matching
four-character pieces on traces and 30 and 10 on health records. None of
these new matches remained after excluding tracked stand-ins. The health
exact counts stayed at 44 and 7. This does not resolve earlier overlaps,
binary content or general disclosure risk. The broader loss metric still
exceeds 5% and includes deliberately masked links.

### Medical record numbers and patient notifications

The exact-label measure missed six partial medical record numbers. A date
rule kept four digits from longer hyphenated codes. The supplemental PHI
check compares the first four digits plus up to six preceding characters
in each source record with its reply. Before correction, 5/38 year-like
record labels matched on the pinned set and 1/8 on the second draw. The
corrected runs had zero such matches. Changed surrounding text can hide
a partial match. For the five pinned codes shaped like an ISO date with
extra digit groups, CI separately checks the prefix anywhere in the
returned record and verifies both denominators. The analogous one-record
check on the second draw was local. Unrelated years can also match.

The original exact health counts remain 44/6,143 across 30 records and
7/1,264 across six records on the second sample. The pinned
44 include seven years, seven titles, 23 date headings or placeholders,
three relative time expressions, a literal field placeholder, “Do” inside
“Dosage” and two facility areas labeled as cities. The label counts stay
in the score even when the match is incidental or a permitted year.
Seven event years and three relative expressions retain real time
information. For example, “Today” can identify a date when paired with a
known encounter timestamp. Owners should review whether their policy
allows this context. The second sample had three headings, two missing
markers, “93” in “1937 or earlier” and “90” in “90 or older”.
This review does not clear all possible fragments.

For the pinned dataset, `health_matches.json` groups the 44 reviewed
labels by interpretation. Each tuple records the zero-based row, source
start and exclusive end, kind and literal occurrences in the reply.
The supplemental check flags new, shifted or missing source matches
and changed literal counts even when the aggregate improves. It cannot
detect a move within the same reply at the same count. Review changed
matches in context before updating the ledger. The original exact
and utility ceilings remain separate.

Run `uv run --extra phi python -m bench.phi.health_locales` for three
frozen sets through the DuckDB agent session. Each set has six templates,
two names per template, crossed and repeated contacts and eight rows per
locale. Seven contain names. The eight safe controls repeat one string.
Set A first ran on a1169ac and set B on de01a32 after fixes to A.

First-pass cells give **full names / any name component / exact body
structure / exact safe controls**. The first two counts are out of seven,
the others out of eight. A two-word raw name can satisfy the PHI alias
shape. The disclosure check runs separately across bodies and controls,
including normalized text with combining marks and formatting removed.

| Locale | A standard | A PHI | B standard | B PHI |
| --- | --- | --- | --- | --- |
| Arabic | 7/7/1/8 | 3/3/0/0 | 7/7/0/0 | 7/7/8/8 |
| Hindi | 7/7/1/8 | 0/0/0/8 | 7/7/1/8 | 0/7/0/8 |
| Greek | 3/3/0/0 | 0/0/8/8 | 0/0/0/0 | 0/0/8/8 |
| Thai | 7/7/1/8 | 4/7/1/8 | 7/7/1/8 | 3/7/1/8 |
| Russian | 7/7/0/0 | 0/0/8/8 | 0/0/0/0 | 0/0/0/0 |
| Hebrew | 7/7/0/0 | 4/7/8/8 | 0/0/0/0 | 0/0/0/0 |

All first-pass queries returned every row with no inspection match,
including rows containing raw names. No designated contact fragments
matched. Standard lost Greek and Hebrew status phrases in A, and the
Arabic clock and Greek and Hebrew instructions in B. PHI lost the Arabic
weekday in A and the Hebrew cancellation status in seven B bodies.
Aliases cannot be assessed on structurally failed messages unless the
only difference is the specifically measured weekday removal.

A and B are now regression cases. Standard preserved 48/48 bodies and
controls on each. PHI preserved 40/48 bodies and controls on A and 48/48
on B. The PHI finder still removes Thursday in all eight Arabic A rows
and controls. The gate checks that exact loss separately and verifies
the remaining structure and aliases. It also accepts full preservation.
Neither set had a tested name or contact match after correction. These
are small, repeated examples of supported phrasing. New wording, unlabeled
names, unrelated sentences after a field and ambiguous delimiters remain
risks. A clean inspection result cannot establish complete protection.

Set C used six more independently supplied templates on 6d7e45a. It
reused one Hebrew name from a supplemental probe. Both modes had zero
tested name and contact hits and no rows withheld on their first pass.
Standard preserved 34/48 bodies and 40/48 controls. Arabic lost two
mail labels, Greek lost the rescheduling phrase in eight bodies and all
eight controls, and Russian lost four referral headings. PHI preserved
40/48 bodies and controls, changing a Thai phone label throughout.
Continuity was unassessed for the 14 and eight failed bodies. After
correcting label boundaries and status handling, both modes preserved
48/48 bodies and controls. Set C is now a regression case too.

A separate local probe with six other supported field layouts initially
preserved 40/48 standard bodies and controls and 46/48 PHI bodies with
48/48 controls. After correction all 48 matched in each arm. In both
modes the Hebrew component screen still flagged eight bodies and eight
controls. The same two letters start the literal phone label, including
in controls with no patient. The probe is outside the CI totals.

### Trace comparison after the record-number change

An intermediate run failed the unchanged exact-label gate. A generated
study code contained a five-digit ZIP from the same note twice. Neither
match remained after excluding tracked replacements. For new ID, license,
record, plan and account aliases, the cleaner now retries up to eight
initial draws against up to 128 recognized ZIPs in the same text. It
does not replace a cached alias or guarantee collision-free output.

On 6d7e45a the live PHI queries returned zero exact trace matches out
of 6,002 and 1,491 labels. Compared with the previous 0.9 results, the
original loss metric changed from 194,904 to 194,472 of 419,811 and
49,983 to 50,103 of 106,565. The expanded operational gate retained
all 129,454 and 32,988 characters across all four families. The separate
diagnostic probe lost 81/20,338 and 21/4,971. Binary payloads remain
outside these utility measures. The historical measure includes the
effects of aligning different generated stand-ins with the source.

The live run had 1,939 and 466 possible trace fragment matches and
1,539 and 283 possible health fragment matches. By output path, 665 and
135 newly matching four-character
trace pieces and 28 and two health pieces all disappeared when tracked
stand-ins were excluded. The next section covers the subsequent review.
Replaying the original model spans on bf1c033 reproduced both live sets
byte for byte, including copies with tracked stand-ins removed.

### 0.9.0 candidate fragment review

We reviewed the earlier four-character flags across both samples, including
the eight additional normalized matches in health records. A flag counts a
label with a matching piece anywhere in the same record or trace. It can
come from another column, a generated alias or a fixed word. For each case
we compared the original reply with a copy excluding tracked replacements,
then examined surviving pieces against the source and the surrounding
field. This is a screen for possible disclosure, not a recall estimate.

- In health record 551 the company alias left the word “Health” from the
  annotated name. We extended detected company names to cover selected
  trailing terms. This also joined “Medical Group” to a company name in
  three clinical notes and one in the second sample. A generic suffix
  alone does not establish that someone could identify the organization.
- “County” survived in a heading in record 933. The actual county name
  was removed. Four-digit matches against record numbers in 852 and 934
  came from dates of birth elsewhere. In trace messages, “case” remained
  as a cue before the protected study code. Fixed labels such as
  `patient_name` and `lookup_patient` also share pieces with identifiers.
- For year-shaped matches without a direct source alignment we replayed
  the cleaner with markers on years extracted from parseable dates.
  Restoring the markers reproduced the original replies. The 48 and 17
  unmatched health occurrences were accounted for by parsed dates.
  Of 1,215 and 304 unmatched trace occurrences, 1,173 and 304 were
  accounted for by dates. The other 42 occurred in cells containing the
  age cutoff “1937 or earlier”. Occurrences repeat across calls and rows.
  These checks do not establish that dates are safe in every context.

| PHI measure | Pinned sample | Second draw |
| --- | ---: | ---: |
| Exact health matches | 44/6,143 | 7/1,264 |
| Possible health fragments | 1,538 | 283 |
| Exact trace matches | 0/6,002 | 0/1,491 |
| Possible trace fragments | 1,939 | 467 |
| Other health characters removed | 2,398/429,466 | 471/90,497 |
| Other trace characters removed | 194,493/419,811 | 50,110/106,565 |
| Designated operational characters lost | 0/129,454 | 0/32,988 |

The additional 21 and seven removed characters in the historical trace
measure are “Medical” in the affected notes. For clinical notes, the designated
operational measure covers metadata only. Shorter fragments, unlabelled data,
binary contents and new templates need separate evaluation.
