"""Run BIRD Mini-Dev's gold SQL straight on the database and through pseudogate, with the answer bench's classes.

The questions and their SQL come from BIRD Mini-Dev (bird.py), written by its authors, not by
the people who build pseudogate. pseudogate serves each database with no config: it labels
columns by their names and values, as on a fresh install. See bench/answers/README.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml

from . import bird
from .classify import CHANGED, CLASSES, TITLES, AmbiguousPairing, Answer, Refusal, classify
from .databases import VARIABLES, Place, _DuckDB, _Postgres
from .run import _cell, _versions, answers_through

DATABASES = ("duckdb", "postgres")
BASELINE = Path(__file__).with_name("public-baseline.json")
REPORT = "answer-bench-public"
NOT_MEASURED = "not-measured"
STATUSES = (*CLASSES, NOT_MEASURED)
STATUS_TITLES = {**TITLES, NOT_MEASURED: "Not measured"}
# Over the largest gold answer (929 rows), so pseudogate's row cap cuts no answer; a fresh
# install's cap is 100.
MAX_ROWS = 10_000
# Seconds; every gold query runs in well under one directly.
QUERY_TIMEOUT = 120
SCHEMA = "answer_bench_bird"  # the Postgres schema the dump is loaded into
READER = "pseudogate_answer_bench_bird"
# Form names for the SQL each database ran.
SQLITE_AS_WRITTEN = "sqlite gold SQL as written"
SQLITE_IN_DUCKDB = "sqlite gold SQL in DuckDB's dialect (sqlglot)"
POSTGRES_AS_WRITTEN = "postgresql gold SQL as written"

logger = logging.getLogger("bench.answers.public")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m bench.answers.public",
        description="Run BIRD Mini-Dev's gold SQL straight on the database and through pseudogate, with no config, "
        "and put each pair in the answer bench's classes.",
    )
    parser.add_argument(
        "--databases", nargs="+", choices=DATABASES, default=None,
        help="databases to run on (default: duckdb, and postgres when PSEUDOGATE_TEST_POSTGRES_DSN is set)",
    )
    parser.add_argument("--bird-databases", nargs="+", metavar="DB_ID", help="run only these BIRD databases, such as superhero")
    parser.add_argument("--cache", type=Path, default=None, help="folder for the downloads (default: the user cache folder)")
    parser.add_argument("--out", type=Path, default=Path("bench-results"), help="folder for the reports (default bench-results)")
    parser.add_argument("--baseline", type=Path, help="exit 1 when pseudogate changes an answer it did not change in this file")
    parser.add_argument("--write-baseline", type=Path, metavar="FILE", help="write this run's classes into FILE")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    databases = args.databases or ["duckdb", *(["postgres"] if os.environ.get(VARIABLES["postgres"]) else [])]
    cache = args.cache or bird.default_cache()
    logger.info("reading BIRD Mini-Dev into %s", cache)
    source = bird.download(cache)
    questions = bird.load_questions(source.questions)
    if args.bird_databases:
        unknown = set(args.bird_databases) - {q.db_id for q in questions}
        if unknown:
            logger.error("BIRD Mini-Dev has no database %s", ", ".join(sorted(unknown)))
            return 2
        questions = [q for q in questions if q.db_id in args.bird_databases]
    quiet = {name: logging.getLogger(name) for name in ("pseudogate", "presidio-analyzer")}
    levels = {name: log.level for name, log in quiet.items()}
    for log in quiet.values():
        log.setLevel(logging.ERROR)
    try:
        measured = {database: run_database(database, questions, source, cache) for database in databases}
    finally:
        for name, log in quiet.items():
            log.setLevel(levels[name])
    report = build_report(questions, measured)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"{REPORT}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown = render_markdown(report)
    (args.out / f"{REPORT}.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    logger.info("wrote %s and %s", args.out / f"{REPORT}.json", args.out / f"{REPORT}.md")
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    if args.write_baseline:
        write_baseline(args.write_baseline, report)
        logger.info("wrote the baseline %s", args.write_baseline)
    problems, notes = compare(report, baseline) if baseline is not None else ([], [])
    for line in notes:
        logger.info("%s", line)
    for line in problems:
        logger.error("%s", line)
    return 1 if problems else 0


def run_database(database: str, questions: list[bird.Question], source: bird.Source, cache: Path, environ=os.environ) -> dict:
    """Each question's result on one database, and the columns pseudogate labelled."""
    results: dict[int, dict] = {}
    labels: dict[str, list[dict]] = {}
    with tempfile.TemporaryDirectory(prefix="answer-bench-public-") as name:
        folder = Path(name)
        for db_id, place in places(database, questions, source, cache, folder, environ):
            mine = [q for q in questions if q.db_id == db_id] if db_id else questions
            detected = folder / f"{database}-{db_id or SCHEMA}.detected.yaml"
            results.update(measure(place, mine, database, detected))
            labels.update(read_labels(detected, db_id or SCHEMA))
    counts = Counter(r["class"] for r in results.values())
    logger.info("%s: %s", database, ", ".join(f"{counts[s]} {STATUS_TITLES[s].lower()}" for s in STATUSES))
    return {"results": dict(sorted(results.items())), "labels": labels}


def places(database: str, questions, source: bird.Source, cache: Path, folder: Path, environ) -> Iterator[tuple[str | None, Place]]:
    """(BIRD database, where it is served) pairs. DuckDB has a file per database; Postgres holds all
    eleven in one schema, as BIRD's dump does, so it gives one pair with no database name."""
    if database == "duckdb":
        files = bird.sqlite_files(source.package, cache / f"bird-mini-dev-{bird.PACKAGE_SHA256[:12]}")
        for db_id in sorted({q.db_id for q in questions}):
            path = folder / f"{db_id}.duckdb"
            logger.info("copying %s into DuckDB", db_id)
            bird.sqlite_to_duckdb(files[db_id], path)
            try:
                yield db_id, Place(["--duckdb", str(path)], lambda path=path: _DuckDB(path))
            finally:
                path.unlink()  # the largest is about 600 MB
    elif database == "postgres":
        admin = environ.get(VARIABLES["postgres"])
        if not admin:
            raise RuntimeError(f"set {VARIABLES['postgres']} to a scratch server to run on postgres")
        with postgres(admin, source.package) as place:
            yield None, place
    else:
        raise ValueError(f"unknown database {database}")


@contextmanager
def postgres(admin: str, package: Path) -> Iterator[Place]:
    """BIRD's dump loaded into the schema answer_bench_bird, read by a role that can only read it."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    password = secrets.token_urlsafe(24)
    reader = sql.Identifier(READER)
    logger.info("loading BIRD's PostgreSQL dump into %s", SCHEMA)
    with psycopg.connect(admin, autocommit=True) as conn:
        _drop_postgres(conn)
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(reader, password))
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
        for statement, data in bird.postgres_statements(bird.postgres_dump_lines(package), SCHEMA):
            if data is None:
                conn.execute(statement)
                continue
            with conn.cursor() as cursor, cursor.copy(statement) as copy:
                batch: list[str] = []
                for line in data:
                    batch.append(line)
                    if len(batch) >= 10_000:
                        copy.write("".join(batch))
                        batch = []
                copy.write("".join(batch))
        conn.execute(sql.SQL("ANALYZE"))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(SCHEMA), reader))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(sql.Identifier(SCHEMA), reader))
    dsn = make_conninfo(admin, user=READER, password=password)
    try:
        yield Place(["--postgres", dsn, "--schema", SCHEMA], lambda: _Postgres(dsn, SCHEMA))
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            _drop_postgres(conn)


def _drop_postgres(conn) -> None:
    from psycopg import sql

    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [READER]).fetchone():
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", [READER])
        conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(READER)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(READER)))


def forms(question: bird.Question, database: str) -> list[tuple[str, str]]:
    """The SQL to try for a question, in order, by form name: the gold SQL as written first."""
    if database == "postgres":
        return [(POSTGRES_AS_WRITTEN, question.sql["postgres"])]
    import sqlglot

    found = [(SQLITE_AS_WRITTEN, question.sql["sqlite"])]
    try:
        found.append((SQLITE_IN_DUCKDB, sqlglot.transpile(question.sql["sqlite"], read="sqlite", write="duckdb")[0]))
    except sqlglot.errors.SqlglotError:
        pass
    return found


def measure(place: Place, questions: list[bird.Question], database: str, detected: Path) -> dict[int, dict]:
    """Each question's class: its gold SQL straight on the database and through pseudogate."""
    connection = place.direct()
    direct: dict[int, tuple[str, str, Answer]] = {}
    results: dict[int, dict] = {}
    try:
        for question in questions:
            errors = []
            for form, sql in forms(question, database):
                try:
                    answer = connection.run(sql)
                except Exception as error:
                    errors.append(" ".join(str(error).split("\n", 1)[0].split()))
                    continue
                if len(answer.rows) > MAX_ROWS:
                    errors.append(f"returns {len(answer.rows)} rows, over the bench's row cap of {MAX_ROWS}")
                else:
                    direct[question.id] = (form, sql, answer)
                break
            if question.id not in direct:
                results[question.id] = _result(question, NOT_MEASURED, f"The database rejected it: {errors[-1]}", "database", None,
                                               forms(question, database)[0][1])
    finally:
        connection.close()
    through = answers_through(
        [*place.source, "--max-rows", str(MAX_ROWS), "--query-timeout", str(QUERY_TIMEOUT), "--detected-file", str(detected)],
        [sql for _, sql, _ in direct.values()],
    )
    for question in questions:
        if question.id not in direct:
            continue
        form, sql, answer = direct[question.id]
        reply = through[sql]
        try:
            verdict = classify(answer, reply, ordered=False)
        except AmbiguousPairing as error:
            results[question.id] = _result(question, NOT_MEASURED, f"The rows could not be paired: {error}", "pairing", form, sql)
            continue
        reason = reply.reason if isinstance(reply, Refusal) else None
        detail = reply.message if isinstance(reply, Refusal) else verdict.detail
        results[question.id] = _result(question, verdict.cls, detail, reason, form, sql, rows=len(answer.rows))
    return results


def _result(question, cls: str, detail: str, reason: str | None, form: str | None, sql: str, rows: int | None = None) -> dict:
    return {
        "db_id": question.db_id,
        "class": cls,
        "reason": reason,
        "pattern": pattern(detail) if cls not in ("same", "same-through-tokens") else None,
        "detail": detail,
        "form": form,
        "sql": sql,
        "direct_rows": rows,
    }


_SUBJECT = re.compile(r"^(.+?) (?:is text\b|is JSON\b|comes back as)")
_SOURCE_COLUMN = re.compile(r"(source column) .+$")
# A row as the classifier shows it, such as ('<token>', 3) or ('Emb... cut at 60 characters.
_ROW = re.compile(r"\((?:'|\"|-?\d|None|True|False|<).*?(?:\.\.\.|\))(?= through| with| direct|$)")
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`")
_NUMBER = re.compile(r"(?<![\w<])-?\d+(?:\.\d+)?(?![\w>])")


def pattern(text: str) -> str:
    """``text`` with the column it names, rows, quoted parts, tokens and numbers replaced, so like reasons group."""
    from pseudogate.tokens import TOKEN_IN_TEXT

    text = " ".join(text.split())
    subject = _SUBJECT.match(text)
    if subject:
        # The column comes again where the message writes SQL with it, never inside its own
        # words: a column named text must not turn "is text or JSON" into "is <column> or JSON".
        name = re.escape(subject.group(1))
        text = re.sub(rf"^{name}|(?<![\w.]){name}(?= =|,|\)| as it is| is text| comes back| only as)", "<column>", text)
    text = _SOURCE_COLUMN.sub(r"\1 <column>", text)
    text = _ROW.sub("<row>", TOKEN_IN_TEXT.sub("<token>", text))
    text = _QUOTED.sub("<quoted>", text)
    return _NUMBER.sub("<n>", text)


def read_labels(detected: Path, place: str) -> dict[str, list[dict]]:
    """The columns pseudogate's value scan labelled in one place (a BIRD database, or the Postgres schema): names and kinds only."""
    if not detected.exists():
        return {}
    saved = yaml.safe_load(detected.read_text(encoding="utf-8")) or {}
    found = [
        {"table": entry["table"], "column": entry["column"], "kind": entry["kind"]}
        for entry in saved.get("detected") or []
    ]
    return {place: sorted(found, key=lambda e: (e["table"], e["column"]))}


def build_report(questions: list[bird.Question], measured: dict[str, dict]) -> dict:
    listed = {q.id: q for q in questions}
    databases = {}
    for database, found in measured.items():
        results = found["results"]
        counts = Counter(r["class"] for r in results.values())
        databases[database] = {
            "questions": len(results),
            "counts": {s: counts[s] for s in STATUSES},
            "forms": dict(Counter(r["form"] for r in results.values() if r["form"])),
            "labels": found["labels"],
            "reasons": reasons(results, listed),
            "results": {str(qid): result for qid, result in results.items()},
        }
    return {
        "bench": "answers-public",
        "format": 1,
        "source": {
            "name": "BIRD Mini-Dev",
            "dataset": bird.DATASET,
            "revision": bird.REVISION,
            "package": bird.PACKAGE_URL,
            "package_sha256": bird.PACKAGE_SHA256,
            "licence": bird.LICENCE,
            "credit": bird.CREDIT,
        },
        "settings": {"max_rows": MAX_ROWS, "query_timeout": QUERY_TIMEOUT, "rows_compared": "as a multiset"},
        "classes": STATUS_TITLES,
        "versions": _versions(),
        "databases": databases,
    }


def reasons(results: dict[int, dict], listed: dict[int, bird.Question]) -> list[dict]:
    """Refused, changed and unmeasured questions grouped by class, reason code and pattern, largest first."""
    groups: dict[tuple, list[int]] = defaultdict(list)
    for qid, result in results.items():
        if result["class"] in ("same", "same-through-tokens"):
            continue
        groups[(result["class"], result["reason"], result["pattern"])].append(qid)
    found = []
    for (cls, reason, text), ids in groups.items():
        example = min(ids)
        found.append({
            "class": cls,
            "reason": reason,
            "pattern": text,
            "count": len(ids),
            "questions": sorted(ids),
            "example": {
                "question": example,
                "db_id": listed[example].db_id,
                "form": results[example]["form"],
                "detail": results[example]["detail"],
            },
        })
    return sorted(found, key=lambda g: (g["class"] == NOT_MEASURED, -g["count"], g["questions"][0]))


def write_baseline(path: Path, report: dict) -> None:
    """Each question's class on each database run, beside the classes of databases not run."""
    baseline = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    baseline["source"] = {"dataset": bird.DATASET, "revision": bird.REVISION, "package_sha256": bird.PACKAGE_SHA256}
    for database, found in report["databases"].items():
        baseline[database] = {qid: result["class"] for qid, result in found["results"].items()}
    path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")


def compare(report: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """Lines naming questions whose answer pseudogate changed where the baseline's did not, and lines on every other move.

    Only a new changed answer fails: which columns the value scan labels varies from one start to
    the next (it reads a random sample of rows), so refusals come and go between runs on the same data.
    """
    problems, notes = [], []
    held_source = baseline.get("source", {})
    if held_source.get("revision") != bird.REVISION or held_source.get("package_sha256") != bird.PACKAGE_SHA256:
        return [], ["the baseline was written for another revision of BIRD Mini-Dev; nothing was compared"]
    for database, found in report["databases"].items():
        held = baseline.get(database, {})
        for qid, result in found["results"].items():
            now, before = result["class"], held.get(qid)
            if now == before:
                continue
            if now == CHANGED:
                problems.append(f"{database} question {qid}: changed, the baseline's {STATUS_TITLES.get(before, 'nothing').lower()}: {result['detail']}")
            elif before is None:
                notes.append(f"{database} question {qid}: {STATUS_TITLES[now].lower()}, with no baseline class yet")
            else:
                notes.append(f"{database} question {qid}: {STATUS_TITLES[now].lower()}, the baseline's {STATUS_TITLES[before].lower()}")
    return problems, notes


def render_markdown(report: dict) -> str:
    databases = list(report["databases"])
    source = report["source"]
    lines = ["# Answer bench: BIRD Mini-Dev", ""]
    lines.append(
        f"Each of BIRD Mini-Dev's gold queries runs straight on the database and through pseudogate, which serves "
        f"each database with no config and labels columns by their names and values, as on a fresh install. "
        f"Rows are compared {report['settings']['rows_compared']}. "
        f"Questions from `{source['dataset']}` at revision `{source['revision']}`; databases from `minidev.zip` with "
        f"SHA-256 `{source['package_sha256']}`. {source['credit']}"
    )
    lines += ["", "| Class | " + " | ".join(databases) + " |", "| --- | " + " | ".join("---:" for _ in databases) + " |"]
    for status in STATUSES:
        lines.append(f"| {STATUS_TITLES[status]} | " + " | ".join(str(report["databases"][d]["counts"][status]) for d in databases) + " |")
    lines.append("| **Questions** | " + " | ".join(f"**{report['databases'][d]['questions']}**" for d in databases) + " |")
    for database in databases:
        found = report["databases"][database]
        lines += ["", f"## {database}", ""]
        lines.append("SQL run: " + ", ".join(f"{form}: {count}" for form, count in found["forms"].items()) + ".")
        kinds = Counter(entry["kind"] for entries in found["labels"].values() for entry in entries)
        lines.append(
            "Columns pseudogate labelled by value: "
            + (", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items(), key=lambda kv: -kv[1])) or "none") + "."
        )
        lines += ["", "| Class | Reason | What pseudogate or the comparison said | Questions | Example |", "| --- | --- | --- | ---: | --- |"]
        for group in found["reasons"]:
            example = group["example"]
            lines.append(
                f"| {STATUS_TITLES[group['class']]} | {group['reason'] or ''} | {_cell(group['pattern'])[:300]} | {group['count']} "
                f"| {example['question']} ({example['db_id']}) |"
            )
        lines += ["", "<details><summary>Labelled columns</summary>", ""]
        for db_id, entries in found["labels"].items():
            lines.append(f"- {db_id}: " + (", ".join(f"`{e['table']}.{e['column']}` {e['kind']}" for e in entries) or "none"))
        lines += ["", "</details>"]
    versions = report["versions"]
    lines += ["", "Measured with " + ", ".join(f"{k} {v}" for k, v in versions.items() if v) + "."]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
