# pseudogate

**Agent data gateway.**

<!-- mcp-name: io.github.zichengalexzhao/pseudogate -->

pseudogate is a gateway between an AI agent and your database. The agent connects
to pseudogate, never to the database, and pseudogate decides what reaches it: one
read-only query at a time, with personal columns returned as stable tokens. The
database computes each token with a keyed hash, so raw names, emails and phone
numbers never leave it, and the agent can still join, group and count on them.
It speaks [MCP](https://modelcontextprotocol.io), so any MCP client can use it,
whatever language the agent or the client is written in.

```
| full_name               | email                  | orders |
| ----------------------- | ---------------------- | ------ |
| PERSON_afd1c68414659734 | EMAIL_ede6d8b11ab23e6d | 12     |
| PERSON_69474da55045901d | EMAIL_04066821811334fb | 10     |
| PERSON_ed00f4473baf9592 | EMAIL_59e00f8149655aec | 9      |
```

It works with DuckDB, Postgres and BigQuery, and it is read-only. Names, emails and
phone numbers inside free-text cells can be tokenized too (see Free text).

## Where the gateway stops

pseudogate protects only what passes through it. The agent talks to pseudogate over
MCP, and pseudogate talks to the database. If an agent, a tool or a client opens its
own database connection (a Postgres DSN, a DuckDB file, BigQuery credentials, a
shell or a Python session on the same machine), that traffic does not pass the
gateway and nothing here limits it. To make the gateway the only way in, give the
agent no database credentials and no access to the file, and let only pseudogate's
own database role (one that can only `SELECT` the tables you serve) connect.

The queries pseudogate accepts are SQL, because that is what the databases it
serves speak. The agent does not need to write Python or any other code, and
pseudogate does not inspect code the agent runs elsewhere.

## Try it

With [uv](https://docs.astral.sh/uv/) installed:

```sh
claude mcp add pseudogate -- uvx pseudogate --demo
```

`--demo` serves a small shop of made-up people on DuckDB. Ask your agent
"Which customers ordered most?" and it answers with tokens. For your own data,
replace `--demo` with `--duckdb PATH`, `--postgres DSN` or `--bigquery PROJECT`
(Postgres and BigQuery need `uvx --from 'pseudogate[postgres]' pseudogate ...` or the
`bigquery` extra).

Any MCP client works the same way: run `pseudogate` over stdio with the options below.

## Tools

| Tool | What it does |
| --- | --- |
| `list_tables` | Tables the agent can read, their descriptions, and which columns come back as tokens |
| `describe_table` | Columns, types, descriptions and three sample rows, already tokenized |
| `run_query` | One read-only `SELECT`, returned as a short table, cut at the row cap with a note |

All three are marked read-only for the client.

## What the agent can and cannot do

Every query is parsed with [sqlglot](https://github.com/tobymao/sqlglot). Each
table with personal columns is replaced by a subquery that turns those columns
into tokens, so everything above it (joins, functions, `SELECT *`, whole-row
references, error messages) sees only tokens.

The agent can:

- join on a personal column: `JOIN newsletter_signups n ON n.email = c.email`
- count people: `COUNT(DISTINCT email)` is the real number
- follow one person across queries: `WHERE email = 'EMAIL_ede6d8b11ab23e6d'`

pseudogate refuses, with a message saying what to do instead:

- comparing a personal column with a typed value, such as `WHERE email = 'a@b.com'`
  or `LIKE '%@example.com'`
- anything but a single `SELECT`: writes, DDL, `SELECT INTO`, `FOR UPDATE`,
  `SET`, `COPY`, several statements
- tables it does not serve, system catalogs and statistics views
- table functions, and functions sqlglot does not recognise unless they are on a
  short list of pure ones (this stops `read_csv`, `query_to_xml`, `getenv` and
  the like); add more with `allow_functions`
- query parameters

## Tokens

A token is the kind, an underscore, and the first 16 hex digits of
HMAC-SHA256(key, value), where value is the column's text form in UTF-8. NULL stays
NULL. The same value gives the same token on DuckDB, Postgres and BigQuery
(dates in ISO form).

Set the key in `PSEUDOGATE_TOKEN_KEY` (at least 16 bytes):

```sh
claude mcp add pseudogate -e PSEUDOGATE_TOKEN_KEY="$(openssl rand -hex 32)" -- \
  uvx pseudogate --duckdb shop.duckdb --config pseudogate.yaml
```

Without it pseudogate makes a random key and warns that tokens change when the
server restarts. The key reaches the database only as two bind parameters (the
HMAC inner and outer pads), never in query text, and pseudogate withholds any reply
that would contain it.

## Unlabelled columns

With no labels at all, pseudogate still guesses from column names. At startup it checks
every column that config, dbt meta and BigQuery policy tags left unlabelled, and it
needs no extra install:

| Column name (also as the last words of a longer name, such as `billing_phone`) | Token kind |
| --- | --- |
| `email`, `e_mail`, `mail`, `emailaddress` | `EMAIL` |
| `phone`, `mobile`, `tel`, `telephone`, `phonenumber` | `PHONE` |
| `first_name`, `last_name`, `full_name`, `surname`, `given_name` (also `firstname`, `lastname`, `fullname`, `givenname`) | `PERSON` |
| `birth_date`, `date_of_birth`, `dob` (also `birthdate`, `dateofbirth`) | `DATE` |
| `ssn`, `national_id`, `passport`, `tax_id` (also `nationalid`, `taxid`) | `ID` |
| `street`, `address`, `postcode`, `zip` (also `zip_code`, `zipcode`, `postal_code`, `postalcode`) | `ADDRESS` |

A trailing `number`, `no`, `num` or `address` is ignored, so `email_address` is `EMAIL`.
Columns of type boolean are skipped: `is_mobile` is a flag, not a phone number.

- `list_tables` marks each such column "detected by name", and the startup log lists
  their names and kinds, never a value.
- A name is a guess. List a column under `public:` to leave it readable; a column
  that has an explicit label keeps that label even when `public:` lists it.
- If no column at all is personal, pseudogate warns at startup that every value
  reaches the agent as it is.
- `detect: off` turns the name rules off. `detect: names` uses the name rules only.
  `detect: values` (the default when Presidio is installed) adds the value checks below.
- `strict: true` goes further: every unlabelled column that can hold text (text, JSON,
  array, struct, map and user-defined types) becomes a `TEXT` token until you list it under `public:`. It is off by default.

```yaml
public: [customers.city, "*.status"]
strict: true
```

## Detection by values

Names miss a column called `contact` or `c1`. When the `presidio` extra and the spaCy
model are installed (see Free text), pseudogate also reads values at startup, with the
rule `pseudogate suggest` uses, and `detect` defaults to `values`. Without them it uses
names only. `detect: values` without them stops startup and says what to install.

For each table it samples 20 rows into memory, spread through the table on DuckDB
(`USING SAMPLE`) and Postgres (`ORDER BY random() LIMIT 20`), and the first 20 rows on
BigQuery through the table data API, which bills no bytes. A table whose rows cannot be
read, such as a BigQuery view, is skipped and logged. It checks only unlabelled text
columns that you have not listed under `public:`, and only the first 1,000 characters of
each cell.

- If at least half of a column's sampled values are wholly one Presidio kind (`PERSON`,
  `EMAIL_ADDRESS` or `PHONE_NUMBER`, score 0.35 or more), the column becomes a token of
  that kind. If the sampled values only hold personal data inside longer text, that
  column's output is cleaned as with `--clean-free-text`. For a plain `SELECT`, pseudogate
  follows each output column back to the columns it reads (through aliases, expressions
  and whole-row reads such as `to_json(t)`) and cleans only the ones that read the
  detected column. For anything it cannot follow (`*`, `COLUMNS()`, positional references
  such as `#2`, `SELECT AS STRUCT`, subqueries, CTEs, `UNION`, column alias lists), it cleans every column of the result.
- The scan runs in the background after startup. Until a table has been checked, a
  query that touches it is refused with "Still checking this table, try again shortly",
  and `list_tables` says which tables are still being checked. If a table's check
  fails, the table stays closed and the log names the error class.
- The decisions are saved to `pseudogate.detected.yaml` beside the config file (or in
  the current folder, or where `--detected-file` says): table, column, kind and
  `how: values`, never a value. Later starts read it and do not scan. A table or column
  that is new since is checked alone. A table whose rows could not be read is saved as
  `unreadable` and skipped on later starts, so the same columns stay raw or tokens
  every start, until `--rescan`. `--rescan` ignores the file and checks everything again.
- The sampled rows stay in memory and are dropped. They are never printed, logged,
  saved or sent anywhere; the log has table names, column names and kinds.
- `list_tables` marks these columns "detected by values".

This is a guess from 20 rows. A column that is mostly empty, or whose first rows differ
from the rest, can be missed, and a column of people's names in a product table
can be hit. To fix a **false hit**, list the column under `public:` (and delete its line
from `pseudogate.detected.yaml`, or `--rescan`). To fix a **miss**, label the column
under `personal:`, or set `strict: true` so every unlabelled text column is tokenized
until you list it under `public:`.

**Startup cost.** Loading Presidio takes about 1 to 2 seconds each start, and scanning
takes about 0.15 seconds per table of four text columns on a laptop. Measured on DuckDB:
the unlabelled demo shop is ready in 1.5 seconds and fully checked in 1.8; a second start
reads the saved file and is ready in 0.7. A scratch database of 200 tables with four
text columns and 1,000 rows each is ready to serve in 0.9 seconds and fully checked in
29; the second start takes 1.6. On Postgres, `ORDER BY random()` reads each whole table,
so a very large table can hit the 30-second statement timeout and be skipped; label its
columns, or list them under `public:`.

## Free text

A note such as "Kenji Bauer called from +1-202-555-0106" holds personal data in a
column no label covers. With `--clean-free-text` (or `clean_free_text: true` in
the config), pseudogate finds names, email addresses and phone numbers in every text cell of
a result with [Presidio](https://microsoft.github.io/presidio/) and replaces each with
the token that value gets in a labeled column, so `PERSON_a01d006d94631ace` in a note
is the same person as in `customers.full_name`.

```sh
pip install 'pseudogate[presidio]'
python -m spacy download en_core_web_lg
claude mcp add pseudogate -- pseudogate --demo --clean-free-text
```

- Presidio runs inside the pseudogate process. The key stays on the server and the text
  goes to no service.
- If cleaning fails, the whole result is withheld. A cell over 20,000 characters is
  replaced by a note saying it was too long to clean.
- A note token equals the labeled column's only when that column is labeled `PERSON`,
  `EMAIL` or `PHONE`. A column labeled with another kind (including `PII` from dbt
  `pii: true` or an unmapped BigQuery policy tag) gives tokens that never match.
- Cleaning sees text as the query returns it. A query that changes the text first, such
  as `CAST(note AS BLOB)`, `hex(note)`, `lower(note)` or splitting it into characters,
  gets names past it. Database error messages that quote a cell are cleaned too.
- Dict keys, lists and structs are cleaned, and a cell with more than 20,000 characters
  of text in all is withheld whole.
- A match must be spelled the same as the stored value to give the same token:
  `Kenji.Bauer@example.com` and `kenji.bauer@example.com` get different tokens.
- Detection is a model's guess. Presidio can miss a name or tokenize a word that is
  not one, so do not treat cleaned text as anonymous.

## Suggesting labels

```sh
pseudogate suggest --duckdb shop.duckdb
```

proposes a `personal:` block for pseudogate.yaml. It works on a plain `pip install
pseudogate`: it matches column names against the rules above and prints
`main.customers.email: EMAIL  # matched by column name`. A name match is a guess, and
so is everything `suggest` prints, so check each line before you keep it.

To check values too, install the extra and the spaCy model:

```sh
pip install 'pseudogate[presidio]' && python -m spacy download en_core_web_lg
```

Without them, `suggest` prints that line as a reminder and still exits 0. With them it
reads the first 20 rows of each table (`--rows N` changes that), checks every text
column that no name matched, and proposes the ones whose values are names, email
addresses or phone numbers:

```
personal:
  main.customers.email: EMAIL  # matched by column name
  main.customers.contact: EMAIL  # 20 of 20 sampled values
```

It also lists columns where personal data sits inside longer text, the ones that need
`clean_free_text`. The rows stay in memory: no value is printed, logged or saved, and
only table and column names, kinds and counts appear. It takes the same source and
config options as the server, so labeled columns are left out. It samples the first
rows, so a column that is empty at the top can be missed.

## Checking dbt models

`pseudogate flow` follows personal columns through a dbt project and fails when one
reaches a table an AI agent reads without being masked. It uses the same labels as the
gateway: `pii` in dbt column meta, and the `personal` entries of `pseudogate.yaml`.

```sh
dbt compile
pseudogate flow --manifest target/manifest.json
```

```
FAIL ai_customer_contacts.sample_email: EMAIL column customers.email reaches ai_customer_contacts.sample_email unmasked
     path: customers -> stg_customers -> ai_customer_contacts  (models/ai/ai_customer_contacts.sql:5, tagged for AI)
1 personal column reaches an AI-facing table unmasked (3 AI-facing tables checked in 8 dbt nodes).
```

Try it on `examples/shop_dbt`, a dbt project over the demo shop with one safe and two
leaking AI-facing models (`dbt compile` there needs a `shop.duckdb` made with
`pseudogate.demo.build_demo_duckdb`).

- **AI-facing** means a model tagged `ai` (change it with `--ai-tag`) or with
  `meta: {ai_facing: true}`, or a model an exposure with such a tag or flag depends on.
- **Cleared** by a hash or masking function (`sha256`, `md5`, `hash`, `mask`, ...; add
  your own with `--mask-function`), by `COUNT`, and by tests such as `IS NULL` or
  `=` that return no value. **Not cleared**: `MIN`, `MAX`, `ANY_VALUE`, `SUM`,
  `COALESCE`, string functions and anything else that can return the value.
- Lineage is followed per column through CTEs, subqueries, joins, unions, window
  functions and `SELECT *`, by reading each model's compiled SQL. Run `dbt compile`,
  not `dbt parse`, so the manifest has it. A Python model, a model without compiled SQL
  and SQL sqlglot cannot read are listed as `WARN`; `--strict` makes them fail.
- Exit code 0 means clean, 1 means a column was found, 2 means a usage or file error.

**Diff mode.** `--base-manifest BASE.json` (the base branch's manifest) reports only
columns that are new compared with it, so an old leak does not block an unrelated change.

**Reports.** `--sarif FILE` writes SARIF 2.1.0 for code scanning and `--comment FILE`
a markdown pull request comment. `--path-prefix DIR` puts the dbt project's folder
before file paths when it is not the repository root.

**GitHub Action.** This repository is also an action:

```yaml
on: pull_request
permissions: {contents: read, pull-requests: write, security-events: write}
jobs:
  flow:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      # build target/manifest.json and base/manifest.json with `dbt compile` here
      - id: flow
        uses: zichengalexzhao/pseudogate@v0.1.0
        with:
          manifest: target/manifest.json
          base-manifest: base/manifest.json   # optional: diff mode
      - if: always()
        uses: github/codeql-action/upload-sarif@v4
        with: {sarif_file: "${{ steps.flow.outputs.sarif-file }}"}
```

It posts one comment on the pull request and updates it on later runs. Inputs:
`manifest`, `base-manifest`, `config`, `ai-tag`, `mask-function`, `project-dir`, `strict`,
`comment`, `sarif-file`.

The check is static: it does not read data, and it cannot see a column that was
copied without a label on the way in. Label the columns at the source.

## Configuration

```yaml
# pseudogate.yaml
schemas: [main]              # schemas (BigQuery: datasets) to serve
personal:                    # column: token kind
  customers.email: EMAIL
  customers.full_name: PERSON
  sales.customers.phone: PHONE   # schema.table.column
  "*.email": EMAIL               # this column in any table
dbt_manifest: target/manifest.json   # relative to this file
max_rows: 100                # row cap per result
clean_free_text: true        # tokenize names, emails and phones inside text cells
public: [customers.city]     # columns the name rules and strict mode leave readable
detect: values               # off | names | values; values when Presidio is installed, else names
strict: false                # true: unlabelled text, JSON and array columns become TEXT tokens
max_bytes: 1000000000        # BigQuery: bytes one query may scan
allow_functions: [jaro_similarity]   # extra functions sqlglot does not know
bigquery:
  datasets: [shop]
  location: US
  policy_tags:               # policy tag name: token kind
    projects/p/locations/us/taxonomies/1/policyTags/2: EMAIL
```

Personal columns come from three places, and a column is personal if any of them
says so (columns still unlabelled are then checked by name, see Unlabelled columns):

- `personal` in the config file; the most specific entry sets the kind
- dbt column meta in `manifest.json`: `pii: EMAIL` sets that kind and `pii: true`
  sets `PII`; table and column descriptions show in `list_tables` and
  `describe_table`
- BigQuery policy tags: a tagged column is personal, with the kind from
  `bigquery.policy_tags` or `PII`; a `RECORD` with a tagged field is personal as a whole

Command line options override the file:

```
pseudogate (--duckdb PATH | --postgres DSN | --bigquery PROJECT | --demo)
        [--config FILE] [--dbt-manifest FILE] [--schema NAME]...
        [--max-rows N] [--max-bytes N] [--clean-free-text] [--rescan] [--detected-file FILE]
pseudogate suggest <same source options> [--rows N]
pseudogate flow [--manifest FILE] [--base-manifest FILE] [--config FILE] [--ai-tag TAG]...
             [--mask-function NAME]... [--path-prefix DIR] [--strict]
             [--sarif FILE] [--comment FILE]
```

Keep a Postgres password in `PGPASSWORD` or `~/.pgpass`, not in the DSN. BigQuery
uses Application Default Credentials.

## Read-only and limits

- DuckDB opens the file read-only with external access off.
- Postgres sessions run read-only with a 30-second statement timeout. Connect as
  a role that can only `SELECT` the tables you serve.
- BigQuery dry-runs each query first and refuses it before it runs when it would
  scan more than `max_bytes`; the real job also carries `maximum_bytes_billed`.
- Results stop at `max_rows` rows, with a note that rows were cut.

## Known limits

- A view is served like a table. Label the personal columns of a view too, or an
  unlabeled view over a personal table returns raw values. A `*.column` entry
  covers a column name everywhere.
- Columns you do not label come back as they are, apart from columns whose names match
  a rule (a guess that misses `contact` or `c1`), plain text columns whose sampled values look
  like names, emails or phones when Presidio is installed (a guess from 20 rows that can miss
  or hit wrongly, see Detection by values), every unlabelled column that can hold text when
  `strict: true`, and names, emails and phone numbers that free-text cleaning finds in
  text cells. A city, a postcode and a date
  together can still point to one person.
- Tokens are pseudonyms. Anyone with the key can compute the token of a value
  they already know. Keep the key secret, and change it to unlink old tokens.
- If Postgres logs statements with their parameters (`log_statement` or
  `log_min_duration_statement`), the pads are logged. Set
  `log_parameter_max_length = 0` for the pseudogate role.
- BigQuery keeps query parameters in the job's metadata, so principals who can
  read the project's jobs can read the pads.
- Expressions over a personal column work on the token: `upper(email)` returns
  the uppercased token and `length(email)` its length.

## Development

```sh
uv sync
uv run pytest
```

The tests use the demo shop (free-text tests need the spaCy model `en_core_web_lg`, which `uv sync` installs) in `src/pseudogate/demo/shop.sql`, where every person is
made up. Optional suites:

- Postgres: set `PSEUDOGATE_TEST_POSTGRES_DSN` to a throwaway database. The tests
  drop and recreate the demo tables there and change its `DateStyle`; with the
  `pg_stat_statements` extension installed they also read query history.
- BigQuery: set `PSEUDOGATE_TEST_BIGQUERY_PROJECT` to a project (a free sandbox
  works). The tests load the demo tables into `PSEUDOGATE_TEST_BIGQUERY_DATASET`
  (default `pseudogate_demo`). They use Application Default Credentials, or an access
  token in `PSEUDOGATE_TEST_BIGQUERY_ACCESS_TOKEN`.

`src/pseudogate/demo/manifest.json` comes from the dbt project in
`examples/shop_dbt`: run `dbt parse` there with a `shop_demo` profile for
dbt-duckdb, then copy `target/manifest.json` and trim it to the three sources.

## License

Apache-2.0
