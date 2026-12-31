# Answer bench

The default local run includes DuckDB and SQLite. SQLite loads the same shop and
clinic without SQL comments on columns. It runs 89 comparisons. The six omitted
queries need ordered-set percentiles, regular expression extraction or MD5, which
the standard SQLite connection lacks. Run only SQLite with
`uv run python -m bench.answers --databases sqlite --baseline bench/answers/baseline.json`.


The bench checks that pseudogate gives an agent the answer the database gives, or refuses and
says what to send instead. It runs each query of a fixed list straight on the database and
through pseudogate, and puts each pair in one class:

| Class | The pair |
| --- | --- |
| Same | The rows are equal. |
| Same through tokens | The rows are equal once each token is read as the one raw value it stands for. |
| Refused with a way forward | pseudogate refused the query, and its message names what to send instead. Where the list gives that follow-up query, the bench runs it too, and the pair takes the worse of the two classes. |
| Refused bare | pseudogate refused the query and names nothing to send instead. |
| Changed | The rows differ in any other way. |

```sh
uv sync
uv run python -m bench.answers
```

The run prints a markdown report and writes it, with the same classes and each query's
detail as JSON, to `bench-results/answer-bench.md` and `bench-results/answer-bench.json`. git
ignores `bench-results/`. It runs on DuckDB, and on Postgres and MySQL when their test
variables are set (see below). On DuckDB it takes a few seconds.

| Option | Default | What it does |
| --- | --- | --- |
| `--databases` | `duckdb`, and `postgres` and `mysql` when their variables are set | the databases to run on |
| `--out` | `bench-results` | the folder for the reports |
| `--baseline FILE` | | exit 1 when a query is changed or its class is worse than in `FILE` |
| `--write-baseline FILE` | | write this run's classes into `FILE`, keeping the classes of databases not run |

The run exits 2 without a report when the list asks for something it cannot measure: a query
the database itself rejects, or one that returns more rows than the demos' `max_rows` of 100,
which pseudogate would cut.

## The queries

[`queries.yaml`](queries.yaml) holds 95 questions an analyst's agent would send: 64 about the
demo shop and 31 about the demo clinic, both made up (`src/pseudogate/demo/shop.sql` and
`src/pseudogate/demo/clinic.sql`). They cover whole-table reads, joins, windows, date math,
percentiles, top-N per group, cohort counts, set operations, CTEs, string functions on personal
and other columns, filters on known values, and free-text reads. Each entry gives the
question in words, its SQL, and where needed the Postgres or MySQL form of the same question.
MySQL has no `percentile_cont`, so the four percentile queries that use it are skipped there.

Six rows returned a wrong answer with no error before pseudogate refused functions that read
a token's letters: `split_part`, `regexp_extract`, `string_split`, `lower` and `md5` on a token
column, and an index into one, such as `full_name[1]`. Their entries keep what they returned
then under `before:`. Each is now refused with a way forward, and its follow-up gives the same
answer through tokens.

An entry's id is its key in the baseline, so an id is never reused for another question.

## How tokens are matched

The bench computes no token. It works out what each token stands for from the two answers
alone:

- A cell that is a token stands for the value in the same place of the direct answer. A cell
  of text that holds tokens, such as a cleaned note, is read as a pattern in which each token
  stands for some text, and must match the direct text. JSON text is compared by what it
  holds, since cleaning can change its spacing.
- One token stands for one value, and one value of a kind has one token, across the whole
  answer. Where rows are compared as a multiset, the bench searches for a pairing of rows that
  keeps this.
- The whole-table reads marked `anchor: true` run first, ordered by each table's key. What a
  token stands for there holds for every later query of that demo. Without that, two people's
  tokens swapped inside one answer would still read one to one.

Rows are compared in order when `ordered: true` says the `ORDER BY` is part of the answer, and
as a multiset otherwise. Floats are compared to 12 significant digits, since pseudogate wraps
each query in its own subqueries and a sum of doubles can come back with its last digits
changed. Column names are not compared: pseudogate rewrites an unaliased expression, so its
name can differ, such as `arg_max(...)` for `max_by(...)`.

A refusal names a way forward when one of its sentences, or a clause after a semicolon, starts
with one of these verbs, or holds `instead` or `can be`: add, ask, call, compare, count,
filter, give, group, join, leave, name, query, read, select, send, sort, tell, use, write.
"Send email as it is, GROUP BY email, ... instead." and "It can be selected, grouped by,
counted and checked for NULL, ..." name one. "The query is not valid DuckDB SQL: ..." does
not.

## Postgres and MySQL

Set the variables the test suite uses, each to a throwaway database as a superuser or `root`
of its server:

```sh
PSEUDOGATE_TEST_POSTGRES_DSN=postgresql://postgres:password@127.0.0.1:5432/pseudogate_test \
PSEUDOGATE_TEST_MYSQL_URL=mysql://root:password@127.0.0.1:3306/pseudogate_test \
uv run python -m bench.answers
```

On Postgres the bench loads the demos into the schemas `answer_bench_shop` and
`answer_bench_clinic`, creates the role `pseudogate_answer_bench` with a password made for the
run, and serves each schema as that role. On MySQL it creates the databases
`answer_bench_shop` and `answer_bench_clinic` from the MySQL copies of the demos and a user
`pseudogate_answer_bench`. It drops all of them, and ends that user's sessions, when it ends.
MariaDB and BigQuery are not run.

## The baseline

[`baseline.json`](baseline.json) holds each query's class on DuckDB, Postgres and MySQL.
`--baseline bench/answers/baseline.json` makes the run exit 1 when a query is changed, whatever
its baseline, or when its class is worse than the baseline's. A class better than the
baseline's is reported, and passes.

The `answer-bench` workflow runs the bench on DuckDB against the baseline on every pull request
and push to `main`. It keeps the reports as an artifact and adds the markdown to the job
summary. The Postgres and MySQL classes come from runs against throwaway servers.

When a change moves a query to a better class, or a new query joins the list, write the
classes with `--write-baseline bench/answers/baseline.json` in the same change, so later
changes keep the gain. A test checks that every listed query has a DuckDB class there.

## What the numbers do not say

- The clinic is served without PHI mode, with value detection. PHI mode changes values on
  purpose, such as a birth date kept as its year and a ZIP code cut to three digits, and the
  classes would call every such answer changed.
- Two documented behaviors would count as changed, so the list leaves them out:
  `substr(column, start, length)` on a cleaned free-text column is cut from the cleaned text,
  not the stored text, and a column that joins a cleaned column with other text, such as
  `coalesce(note, 'none')`, shows `[personal data]` in place of each value found.
- Same through tokens says the answer holds once each token is read back as its value. The
  agent sees only the tokens: it can count, group and join on them, but not sort people by a
  tokenized birth date.
- Refused with a way forward says the refusal names something to send. The follow-up can
  answer less than was asked: the five oldest customers are refused because sorting reads
  the birth date, and the follow-up returns each customer's birth date as a token.
- The bench checks answers, not what leaves the database. A column pseudogate serves as stored
  counts as same. The leak fuzzer in `tests/test_leak_fuzz.py` and the PHI bench check leaks.
- No query in the list is refused bare. The list holds what an analyst would ask; a write or
  SQL that does not parse would be refused bare.
- The demos are small: 40 customers, 146 orders, 8 patients and 7 visits. The people who build
  pseudogate wrote the list, knowing what it refuses.

## BIRD Mini-Dev: gold SQL written by other people

The list above was written by the people who build pseudogate. The public run takes its
questions from [BIRD Mini-Dev](https://github.com/bird-bench/mini_dev), a text-to-SQL set of
500 questions over 11 databases whose gold SQL its authors wrote, and runs each gold query
straight on the database and through pseudogate with the same classes:

```sh
uv sync
uv run python -m bench.answers.public
```

It writes `bench-results/answer-bench-public.md` and `bench-results/answer-bench-public.json`.
The JSON holds each question's SQL, class and pseudogate's whole message.

| Option | Default | What it does |
| --- | --- | --- |
| `--databases` | `duckdb`, and `postgres` when `PSEUDOGATE_TEST_POSTGRES_DSN` is set | the databases to run on |
| `--bird-databases DB_ID ...` | all 11 | run only these BIRD databases, such as `superhero` |
| `--cache` | the user cache folder's `pseudogate-bench` | the folder for the downloads |
| `--out` | `bench-results` | the folder for the reports |
| `--baseline FILE` | | exit 1 when pseudogate changes an answer that `FILE` does not hold changed |
| `--write-baseline FILE` | | write this run's classes into `FILE`, keeping the classes of databases not run |

### The data and its licence

The run downloads two things into the cache folder (`~/.cache/pseudogate-bench` on Linux,
`~/Library/Caches/pseudogate-bench` on macOS), checks each against a SHA-256 written in
[`bird.py`](bird.py), and keeps nothing in the repository:

- the questions with their SQLite and PostgreSQL gold SQL, from the Hugging Face dataset
  `birdsql/bird_mini_dev` at revision `5b256b5a9c17478f06ed6912612e9a14d17065c8`;
- the databases, from the authors' `minidev.zip` (about 800 MB, SHA-256
  `cc48ba16838204e4e214512030cb572eeb5f7bcdd999bae4b9b6ff12ec13b92f`): a SQLite file per
  database and a PostgreSQL dump holding all eleven. The run takes the SQLite files out of it,
  about 1.5 GB more.

The dataset card on Hugging Face gives the licence as CC BY-SA 4.0, and so does the README of
the authors' GitHub repository, which has no licence file. The Hugging Face files are dated
after `minidev.zip`; all 500 SQLite gold queries run without an error on its SQLite files.

### How it runs

- DuckDB: each SQLite file is copied into a DuckDB file of its own in a temporary folder, and
  deleted after its questions run. A column's type follows what SQLite stores in it: integers
  become `BIGINT`, reals or integers and reals `DOUBLE`, text `VARCHAR` and blobs `BLOB`; any
  other mix is copied as text, and a column of nothing but NULL takes its declared type. Dates
  that SQLite stores as text stay text. The SQLite gold SQL runs as written, and where DuckDB
  rejects it, as sqlglot translates it from SQLite to DuckDB.
- Postgres: the dump is loaded into the schema `answer_bench_bird`, which the role
  `pseudogate_answer_bench_bird`, with a password made for the run, can only read. The
  PostgreSQL gold SQL runs as written. The run drops both when it ends.
- pseudogate serves each database with no `pseudogate.yaml`, as on a fresh install: it labels
  columns by their names and by its value scan, with Presidio, which `uv sync` installs. Only
  `max_rows` (10,000, over the largest gold answer of 929 rows) and `query_timeout` (120 s)
  are raised.
- Rows are compared as a multiset: BIRD's questions do not say which `ORDER BY` is part of the
  answer.
- A question is not measured when the database rejects every form of its gold SQL, such as a
  SQLite `CAST` of text to a number that DuckDB refuses, or when its rows cannot be paired.

The report counts the classes on each database, says which form of the SQL ran, lists the
columns the value scan labelled, and groups the refused, changed and unmeasured questions by
class, reason code and message, with column names, quoted values, tokens and numbers replaced,
naming the lowest question id in each group as its example.

### Its baseline

[`public-baseline.json`](public-baseline.json) holds each question's class on DuckDB and
Postgres. `--baseline bench/answers/public-baseline.json` makes the run exit 1 only when a
question is changed and its baseline class is not; every other move is printed. The value scan
reads a random sample of each column's rows at each start, so which columns it labels, and
which queries are refused, moves between runs on the same data. Across five runs, same ranged
from 146 to 167 on DuckDB and from 180 to 221 on Postgres, and refused with a way forward from
200 to 220 and from 246 to 287; 57 questions on DuckDB and 112 on Postgres took more than one
class.

Question 97 (`card_games`) came back changed in all five Postgres runs. In [cleaned free
text](../../README.md#free-text), a lone first or last name intentionally shares its full
name's token when it matches just one full name in the same cell. That keeps both mentions
linked, but the bench requires each token to match one exact value. The two spellings alone
are enough for a changed verdict. Question 97 stays in the run and is reported as changed;
its existing baseline entry means the run does not fail on it.

The `answer-bench-public` workflow runs the bench on DuckDB and Postgres each week and when
started by hand, and keeps the reports as an artifact. A new revision of BIRD Mini-Dev needs
new pins in `bird.py` and a new baseline.

### What these numbers do not say

- BIRD's questions were written to test text-to-SQL, not privacy. Many ask for a named
  person's details, such as a driver by first and last name, and pseudogate refuses those by
  design, since those columns come back as tokens.
- A column of codes, such as an id or a colour, is served as cleaned text when one value of
  its sample looks personal, and queries that filter, sort or join on it are refused. These
  refusals count as refused with a way forward.
- Not measured is about the database, not pseudogate: DuckDB rejects SQL that only SQLite
  reads.
- With a `pseudogate.yaml` that labels the columns, the classes would differ.
