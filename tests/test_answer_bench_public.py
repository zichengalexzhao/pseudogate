"""The answer bench's public run: bench/answers/public.py, reading BIRD Mini-Dev through bench/answers/bird.py.

Intent: extend the answer bench with gold SQL written by other people. The loader takes each
database's SQLite file out of BIRD Mini-Dev's package and copies it into DuckDB with every value
as SQLite stores it, and loads the package's PostgreSQL dump into a schema of its own that a
read-only role reads and that is dropped afterwards. Each gold query runs straight on the
database and through pseudogate with no config, and the answer bench's own classifier puts each
pair in a class; the report counts the classes and groups refusals by reason with one example
each. The scheduled run fails only on an answer pseudogate changes where the baseline's was not
changed, as refusals move between runs on the same data.

The fixture is a made-up pottery club in BIRD Mini-Dev's layout (tests/fixtures/bird_mini_dev):
its SQLite file sits where the package keeps each database's, its dump has the form of the
package's PostgreSQL dump, and its questions have BIRD's fields.
"""

from __future__ import annotations

import os
import sqlite3
import zipfile
from pathlib import Path

import pytest

from bench.answers import bird, public
from bench.answers.classify import CHANGED, REFUSED_WAY_FORWARD, SAME, SAME_THROUGH_TOKENS

FIXTURE = Path(__file__).parent / "fixtures" / "bird_mini_dev"
POSTGRES = os.environ.get("PSEUDOGATE_TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not POSTGRES, reason="set PSEUDOGATE_TEST_POSTGRES_DSN to a scratch server")


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> bird.Source:
    """The fixture laid out as BIRD Mini-Dev's download: two question files and the database package."""
    folder = tmp_path_factory.mktemp("bird")
    database = folder / "pottery_club.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript((FIXTURE / "pottery_club.sql").read_text(encoding="utf-8"))
    connection.close()
    package = folder / "minidev.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.write(database, f"{bird.SQLITE_FOLDER}/pottery_club/pottery_club.sqlite")
        archive.writestr(
            f"{bird.SQLITE_FOLDER}/pottery_club/database_description/member.csv",
            "original_column_name,column_description\nmember_id,the member's id\n",
        )
        archive.write(FIXTURE / "BIRD_dev.sql", bird.POSTGRES_DUMP)
    questions = {"sqlite": FIXTURE / "mini_dev_sqlite.jsonl", "postgres": FIXTURE / "mini_dev_postgresql.jsonl"}
    return bird.Source(questions, package)


def test_each_question_carries_its_sqlite_and_postgresql_gold_sql(source):
    questions = bird.load_questions(source.questions)
    assert [q.id for q in questions] == list(range(12))
    assert {q.db_id for q in questions} == {"pottery_club"}
    assert questions[3].sql == {
        "sqlite": """SELECT STRFTIME('%Y', "Event Date") FROM event ORDER BY "Event Date" DESC LIMIT 1""",
        "postgres": """SELECT TO_CHAR(CAST("Event Date" AS TIMESTAMP), 'YYYY') FROM event ORDER BY "Event Date" DESC LIMIT 1""",
    }


def test_duckdb_holds_each_value_as_the_sqlite_file_stores_it(source, tmp_path):
    import duckdb

    files = bird.sqlite_files(source.package, tmp_path / "taken")
    assert list(files) == ["pottery_club"]  # the description files stay in the package
    tables = bird.sqlite_to_duckdb(files["pottery_club"], tmp_path / "pottery_club.duckdb")
    assert {t.name: t.rows for t in tables} == {"event": 6, "kiln_log": 3000, "member": 8}
    types = {(t.name, c.name): c.type for t in tables for c in t.columns}
    assert types["event", "seats"] == "VARCHAR"  # integers and the text 'open'
    assert types["event", "cone"] == "DOUBLE"  # integers and reals
    assert types["member", "locker"] == "BIGINT"  # only NULL, declared INTEGER
    assert types["member", "Join Date"] == "VARCHAR"  # declared DATE, stored as text

    copied = duckdb.connect(str(tmp_path / "pottery_club.duckdb"), read_only=True)
    event = copied.execute('SELECT seats, cone, "Event Date", flyer FROM event ORDER BY event_id').fetchall()
    member = copied.execute('SELECT member_id, email, "Join Date", "Dues Paid", studio_key, locker FROM member ORDER BY member_id').fetchall()
    counters = copied.execute("SELECT sum(counter) FILTER (reading_id < 3000), max(counter) FROM kiln_log").fetchone()
    copied.close()
    assert [row[0] for row in event] == ["12", "8", "open", "10", "open", "14"]
    assert [row[1] for row in event] == [6.0, 5.5, 6.0, 10.0, 6.5, 6.0]
    assert event[0][2] == "2023-02-04 10:00:00"
    assert [row[3] for row in event] == [b"\x89PNG", None, None, b"\xff\xd8\xff\xe0", None, None]
    assert member[1] == ("mem02", "tamsin.okoro@example.org", "2023-01-08", 60.0, 4, None)
    assert [row[4] for row in member[-2:]] == [1099511627776, 1099511627790]
    assert counters == (2999 * 3000 // 2, 1099511627776)  # 1 to 2,999, then one past 2**40


@pytest.mark.parametrize(
    "database, expected",
    [
        pytest.param("duckdb", {4: public.NOT_MEASURED}, id="duckdb"),
        pytest.param("postgres", {4: SAME}, id="postgres", marks=needs_postgres),
    ],
)
def test_each_gold_query_is_put_in_an_answer_bench_class(source, tmp_path, detector, monkeypatch, database, expected):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    questions = bird.load_questions(source.questions)
    environ = {"PSEUDOGATE_TEST_POSTGRES_DSN": POSTGRES} if POSTGRES else {}
    found = public.run_database(database, questions, source, tmp_path, environ)
    classes = {qid: result["class"] for qid, result in found["results"].items()}
    assert classes == {
        0: SAME,  # a count
        1: SAME_THROUGH_TOKENS,  # emails, which pseudogate returns as tokens
        2: REFUSED_WAY_FORWARD,  # a first name compared with a typed name
        3: SAME,
        5: SAME,
        6: REFUSED_WAY_FORWARD,  # a last name compared with a typed name
        7: SAME,  # the largest studio key, past 2**40
        8: REFUSED_WAY_FORWARD,  # sorted by first name
        9: REFUSED_WAY_FORWARD,  # sorted by last name
        10: SAME,  # a keyword search on an event's notes, free text matched after cleaning
        11: SAME,  # a keyword search on a member's bio, free text matched after cleaning
        **expected,  # question 4 casts 'open' to an integer, which only SQLite reads as 0
    }
    if database == "duckdb":
        assert found["results"][3]["form"] == public.SQLITE_IN_DUCKDB  # DuckDB's strftime takes the format second
        assert found["results"][4]["reason"] == "database"

    groups = public.reasons(found["results"], {q.id: q for q in questions})
    refusals = {g["reason"]: g for g in groups if g["class"] == REFUSED_WAY_FORWARD}
    # One group per reason, though each pair of questions names two columns.
    assert {reason: g["questions"] for reason, g in refusals.items()} == {
        "typed-filter": [2, 6], "token-math": [8, 9],
    }
    assert refusals["typed-filter"]["example"]["question"] == 2


@needs_postgres
def test_the_dump_loads_into_its_own_schema_for_a_read_only_role_and_is_dropped_after(source):
    import psycopg
    from psycopg import sql

    with public.postgres(POSTGRES, source.package) as place:
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(sql.SQL("ALTER ROLE {} SET DateStyle = 'SQL, DMY'").format(sql.Identifier(public.READER)))
        connection = place.direct()
        try:
            event = connection.run("SELECT seats, cone, flyer FROM event ORDER BY event_id").rows
            member = connection.run('SELECT email, "Join Date"::text, studio_key FROM member ORDER BY member_id').rows
        finally:
            connection.close()
        with psycopg.connect(place.source[1]) as reader:
            assert reader.execute("SHOW DateStyle").fetchone() == ("SQL, DMY",)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute(f"DELETE FROM {public.SCHEMA}.member")
    assert [row[0] for row in event] == ["12", "8", "open", "10", "open", "14"]
    assert bytes(event[0][2]) == b"\x89PNG"
    assert member[1] == ("tamsin.okoro@example.org", "2023-01-08", 4)
    with psycopg.connect(POSTGRES) as admin:
        assert admin.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [public.SCHEMA]).fetchone() is None
        assert admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [public.READER]).fetchone() is None


def _report(classes: dict[str, str]) -> dict:
    results = {qid: {"class": cls, "detail": f"detail of {qid}"} for qid, cls in classes.items()}
    return {"databases": {"duckdb": {"results": results}}}


def test_the_scheduled_run_fails_only_on_an_answer_changed_where_the_baseline_was_not():
    held = {"source": {"dataset": bird.DATASET, "revision": bird.REVISION, "package_sha256": bird.PACKAGE_SHA256}}
    baseline = {**held, "duckdb": {"1": SAME, "2": SAME, "3": CHANGED, "4": REFUSED_WAY_FORWARD}}
    now = _report({"1": CHANGED, "2": REFUSED_WAY_FORWARD, "3": CHANGED, "4": SAME})
    problems, notes = public.compare(now, baseline)
    assert len(problems) == 1 and problems[0].startswith("duckdb question 1: changed")
    assert [line.split(":")[0] for line in notes] == ["duckdb question 2", "duckdb question 4"]

    other_revision = {**baseline, "source": {**held["source"], "revision": "0" * 40}}
    problems, notes = public.compare(now, other_revision)
    assert problems == [] and len(notes) == 1
