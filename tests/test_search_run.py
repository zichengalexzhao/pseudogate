"""Keyword searches on cleaned text, answered in two queries on DuckDB, Postgres, MySQL and MariaDB.

Intent: from the plan for keyword search on cleaned text, the step that runs a search the SQL
checks accept (tests/test_search_checks.py owns which shapes those are), and the step that
carries it to every database pseudogate serves (BigQuery's tests are in tests/test_bigquery.py).
The first query reads each different text of the column with no term and no LIKE, and past
search_rows the search is refused whatever the term. Each text is cleaned as a reply cleans it,
every word the search word list does not take is masked, and the term is matched there by the
database's own ILIKE or LIKE rule: on MySQL and MariaDB by the column's collation, so LIKE
'%Refund%' matches as the server itself would. The second query is the agent's, with each search
replaced by a test of the md5 digests of the matching texts, so NULL notes behave as SQL's ILIKE,
and a latin1 column or a database that is not UTF-8 gets digests that match. The database never receives the term or a
LIKE, ILIKE or regex on the column; digests never reach a reply or the audit log; the reply, and a
Postgres client in a notice, is told the column was matched after cleaning. A word never matches
inside a token. A text too long to clean refuses the search and a cleaning
failure withholds the result. search: false or a list of columns in pseudogate.yaml turns search
off or limits it, and what the agent reads about the columns says which take one.

The demo shop is served as on a plain install unless a test patches the Presidio detector in.
Made-up notes stand in for text holding a password, a street address and a name.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import replace

import duckdb
import pytest
from conftest import MYSQL_READER, POSTGRES_DSN, READER_ROLE, MySQLServer, open_gateway, table_rows
from test_free_text import KENJI, KENJI_PHONE
from test_pg_endpoint import described_types
from test_pg_endpoint import serve as serve_pg
from test_search_checks import ACCEPTED, HELD, SEARCHABLE

from pseudogate.backends import DatabaseError, QueryTimeout
from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.demo import DEMO_CONFIG
from pseudogate.gateway import GatewayError
from pseudogate.rewrite import rewrite
from pseudogate.server import build_server, tool_descriptions

DIGEST = re.compile(r"\b[0-9a-f]{32}\b")
# What no statement sent for a search may hold besides the term itself.
MATCHERS = re.compile(r"\b(?:i?like|similar|glob|regexp\w*|rlike|strpos|position|contains)\b|~", re.IGNORECASE)
REPLY_LINE = "note was matched after cleaning: only common English words and whole tokens are searched."

# Made-up notes: a password, a street address, a NULL and ordinary words. Cleaning turns the
# password and the address into tokens, so a search for a word inside them reads nothing.
PROBE_NOTES = [
    "Reset requested, the old password: sunshine no longer opens the account.",
    "Ship the spare part to 12 Oak Street, Springfield, IL 62704.",
    "Customer asked for a refund of the late order.",
    None,
    "Wrong color, sent a replacement.",
]


def watch(gateway, monkeypatch) -> list[tuple[str, tuple]]:
    """Each statement the gateway sends from now on, with the digest lists bound to it."""
    sent = []
    execute = gateway.backend.execute

    def watched(query, *rest):
        sent.append((query.sql, query.digests))
        return execute(query, *rest)

    monkeypatch.setattr(gateway.backend, "execute", watched)
    return sent


def count(gateway, sql: str) -> int:
    [[found]] = table_rows(gateway.run_query(sql))
    return int(found)


@pytest.fixture
def shop(shop_source, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    yield gateway
    _close(gateway)


@pytest.fixture
def presidio_shop(backend_source, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway(*backend_source, "--clean-free-text", monkeypatch=monkeypatch)
    yield gateway
    _close(gateway)


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def notes_table(request, tmp_path, monkeypatch):
    """Serve a made-up notes(id, note) table on each database: call it with the notes and the
    lines of pseudogate.yaml, and it returns the gateway, closed after the test. On MySQL and
    MariaDB ``note_type`` sets the column's type, character set and collation."""
    opened = []
    servers: list[MySQLServer] = []

    def make(notes: list[str | None], config: str = "", note_type: str = "MEDIUMTEXT"):
        rows = list(enumerate(notes, 1))
        if request.param == "duckdb":
            path = tmp_path / f"notes{len(opened)}.duckdb"
            with duckdb.connect(str(path)) as con:
                con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, note VARCHAR)")
                con.executemany("INSERT INTO notes VALUES (?, ?)", rows)
            source = ["--duckdb", str(path)]
        elif request.param == "postgres":
            source = ["--postgres", postgres_notes(request, rows), "--schema", "search_run"]
        else:
            servers[:] = [request.getfixturevalue(f"{request.param}_shop")]
            source = ["--mysql", mysql_notes(servers[0], rows, note_type)]
        file = tmp_path / f"pseudogate{len(opened)}.yaml"
        file.write_text(config, encoding="utf-8")
        monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "test-key-for-search-run-0123456789")
        args = [*source, "--config", str(file), "--detected-file", str(tmp_path / f"detected{len(opened)}.yaml")]
        gateway = build_gateway(parse_args(args))
        if gateway.scan:
            gateway.scan.join()
        opened.append(gateway)
        return gateway

    yield make
    for gateway in opened:
        _close(gateway)
    if request.param == "postgres" and POSTGRES_DSN:
        import psycopg

        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS search_run CASCADE")
    if servers:
        conn = servers[0].admin()
        try:
            with conn.cursor() as cursor:
                cursor.execute("DROP DATABASE IF EXISTS search_run")
        finally:
            conn.close()


# How a refusal names the notes table on each database: MySQL and MariaDB name it by its database.
TABLE = {"duckdb": "main.notes", "postgres": "search_run.notes", "mysql": "search_run.notes"}


def mysql_notes(server: MySQLServer, rows, note_type: str) -> str:
    """The notes in the search_run database of a MySQL or MariaDB server, readable by the reader
    user; its URL."""
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("DROP DATABASE IF EXISTS search_run")
            cursor.execute("CREATE DATABASE search_run DEFAULT CHARACTER SET utf8mb4")
            cursor.execute(f"CREATE TABLE search_run.notes (id INTEGER PRIMARY KEY, note {note_type})")
            cursor.executemany("INSERT INTO search_run.notes VALUES (%s, %s)", rows)
            cursor.execute(f"GRANT SELECT ON search_run.* TO '{MYSQL_READER}'@'%'")
    finally:
        conn.close()
    return server.url(MYSQL_READER, "search_run")


def mysql_count(server: MySQLServer, where: str) -> int:
    """The count the server itself gives for ``where`` on the raw notes, signed in as root."""
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM search_run.notes WHERE {where}")
            return cursor.fetchone()[0]
    finally:
        conn.close()


def postgres_notes(request, rows) -> str:
    """The notes in search_run.notes of the test database, readable by the reader role; its DSN."""
    dsn = request.getfixturevalue("postgres_demo")
    import psycopg
    from psycopg import sql

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS search_run CASCADE")
        conn.execute("CREATE SCHEMA search_run")
        conn.execute("CREATE TABLE search_run.notes (id INTEGER PRIMARY KEY, note TEXT)")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO search_run.notes VALUES (%s, %s)", rows)
        reader = sql.Identifier(READER_ROLE)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA search_run TO {}").format(reader))
        conn.execute(sql.SQL("GRANT SELECT ON search_run.notes TO {}").format(reader))
    return dsn


# ---- What reaches the database -----------------------------------------------------------------


# Each accepted shape's answer, as the same SQL gives it on the raw demo notes: the words these
# search for are listed words that cleaning leaves as they are, and LIKE keeps case, so
# LIKE '%refund%' misses note 5's "Refund". The email token stands where note 1 had the address.
ANSWERS = {
    "where-ilike": [["1"]],
    "where-not-ilike": [["4"]],
    "where-like": [["1"]],
    "where-not-like": [["2"], ["3"], ["4"], ["5"]],
    "join-on": [["Milltown"]],
    "case-when": [["0"]],
    "filter": [["1"]],
    "email-token": [["1"]],
    "joined": [["3"], ["5"]],
    "qualified": [["3"], ["5"]],
}
# On MySQL and MariaDB, whose demo note column has the server's default collation, LIKE ignores
# case as the server's own LIKE does there: '%parcel%' also matches note 4's "Parcel", and
# '%refund%' note 5's "Refund".
MYSQL_ANSWERS = {
    **ANSWERS,
    "where-like": [["1"], ["4"]],
    "where-not-like": [["2"], ["3"], ["5"]],
    "case-when": [["1"]],
}


@pytest.mark.parametrize("case", ACCEPTED, ids=lambda case: case.id)
def test_an_accepted_search_answers_without_its_term_or_a_matcher_reaching_the_database(
    shop_source, shop, monkeypatch, case
):
    database = shop_source[0]
    if database not in case.sql:
        pytest.skip(f"{database} has no such form")
    sent = watch(shop, monkeypatch)
    reply = shop.run_query(case.sql[database])
    assert sorted(table_rows(reply)) == (MYSQL_ANSWERS if database == "mysql" else ANSWERS)[case.id]
    first, *rest = sent
    q = "`" if database == "mysql" else '"'
    assert re.fullmatch(
        rf"SELECT DISTINCT {q}note{q}, MD5\({q}note{q}\) FROM \S+ WHERE NOT {q}note{q} IS NULL LIMIT 100001", first[0]
    )
    assert len(rest) == 1 and re.search(r"MD5\((\w+\.)?note\)", rest[0][0].replace(q, ""))
    for statement, digests in sent:
        assert not MATCHERS.search(statement), statement
        literals = re.findall(r"'((?:[^']|'')*)'", statement)
        for term, _, _ in case.searches:
            assert not [text for text in literals if term.lower() in text.lower()], statement
            assert not [d for found in digests for d in found if term.lower() in d.lower()]


def test_refund_counts_1_and_the_reply_says_the_note_was_matched_after_cleaning(shop):
    reply = shop.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
    assert table_rows(reply) == [["1"]]
    assert reply.splitlines()[-1] == REPLY_LINE
    assert not DIGEST.search(reply)


def test_a_listed_word_inside_a_name_left_in_the_text_counts_0(shop):
    # A plain install leaves Ana Farah's name in note 2; far is a listed word, Farah is not, so it is masked.
    assert count(shop, "SELECT count(*) FROM support_notes WHERE note ILIKE '%far%'") == 0


def test_a_listed_word_that_is_a_tokens_kind_counts_0(shop):
    # The plan: only listed words and whole tokens can match. No demo note holds the word phone or
    # email, though notes 1 to 3 hold PHONE_ and EMAIL_ tokens where the numbers and addresses were.
    for search in ("note ILIKE '%phone%'", "note ILIKE '%email%'", "note LIKE '%PHONE%'"):
        assert count(shop, f"SELECT count(*) FROM support_notes WHERE {search}") == 0, search


def test_kenjis_phone_token_counts_2_on_a_plain_install(shop):
    # Notes 1 and 3 both hold his phone number.
    assert count(shop, f"SELECT count(*) FROM support_notes WHERE note LIKE '%{KENJI_PHONE}%'") == 2


def test_kenjis_name_token_counts_2_with_presidio(presidio_shop):
    assert count(presidio_shop, f"SELECT count(*) FROM support_notes WHERE note ILIKE '%{KENJI}%'") == 2


@pytest.mark.parametrize("presidio", [True, False], ids=["presidio", "plain"])
def test_a_word_inside_a_password_or_an_address_counts_0(notes_table, monkeypatch, request, presidio):
    if presidio:
        monkeypatch.setattr("pseudogate.cli.Detector", lambda: request.getfixturevalue("detector"))
    gateway = notes_table(PROBE_NOTES)
    # On a plain install sunshine is refused as a name (tests/test_search_words.py), so only oak is asked.
    for word in ["sunshine", "oak"] if presidio else ["oak"]:
        assert count(gateway, f"SELECT count(*) FROM notes WHERE note ILIKE '%{word}%'") == 0, word
    # The same notes are read: words outside the password and the address are found.
    assert count(gateway, "SELECT count(*) FROM notes WHERE note ILIKE '%reset%' OR note ILIKE '%spare%'") == 2


def test_grace_counts_0_with_presidio(notes_table, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = notes_table([*PROBE_NOTES, "Grace Yilmaz asked for a gift receipt."])
    assert count(gateway, "SELECT count(*) FROM notes WHERE note ILIKE '%grace%'") == 0
    assert count(gateway, "SELECT count(*) FROM notes WHERE note ILIKE '%gift receipt%'") == 1


# ---- The budget ---------------------------------------------------------------------------------


def test_a_column_one_text_over_search_rows_is_refused_alike_for_a_present_and_an_absent_word(
    notes_table, monkeypatch
):
    # Four different texts and a NULL fit search_rows: 4, as a NULL is not a text to clean.
    fits = notes_table(PROBE_NOTES, "search_rows: 4\n")
    assert count(fits, "SELECT count(*) FROM notes WHERE note ILIKE '%refund%'") == 1
    over = notes_table([*PROBE_NOTES, "Asked for a gift receipt."], "search_rows: 4\n")
    sent = watch(over, monkeypatch)
    refusals = []
    for word in ("refund", "zebra"):
        with pytest.raises(GatewayError) as refusal:
            over.run_query(f"SELECT count(*) FROM notes WHERE note ILIKE '%{word}%'")
        refusals.append((refusal.value.reason, str(refusal.value)))
    table = TABLE[over.catalog.dialect]
    assert refusals[0] == refusals[1] == (
        "search-rows",
        f"A search on note cleans each different text it reads before it matches, at most 4, and note in {table} "
        f"holds more. A condition AND-ed with the search at the top of its WHERE that reads only other columns of "
        f"{table}, not cleaned text, such as a range of IDs or dates, narrows what it reads, unless it calls a "
        "function such as now(). Otherwise answer without the search, or ask the person running pseudogate to raise "
        "search_rows.",
    )
    assert len(sent) == 2 and sent[0][0] == sent[1][0]  # the first query alone, the same both times


# ---- NULL --------------------------------------------------------------------------------------


def test_a_null_note_matches_neither_a_search_nor_its_not_as_in_sql(notes_table):
    gateway = notes_table(PROBE_NOTES)
    reply = gateway.run_query(
        "SELECT CASE WHEN note ILIKE '%refund%' THEN 'match' WHEN note NOT ILIKE '%refund%' THEN 'other' "
        "ELSE 'neither' END AS seen, count(*) AS n FROM notes GROUP BY seen ORDER BY seen"
    )
    assert table_rows(reply) == [["match", "1"], ["neither", "1"], ["other", "3"]]
    assert count(gateway, "SELECT count(*) FROM notes WHERE NOT (note LIKE '%refund%')") == 3
    # No note holds zebra, so the NULL note is the one row the NOT leaves out, as in SQL.
    assert count(gateway, "SELECT count(*) FROM notes WHERE note NOT ILIKE '%zebra%'") == 4


# ---- LIKE by the database's own rules, and digests in any encoding ------------------------------

# Made-up notes whose words cleaning leaves as they are, beside an email address, which makes the
# value scan clean the column. The first three differ only in case or in the spaces after them,
# which a MySQL _ci or PAD SPACE collation takes for one text.
COLLATION_NOTES = [
    "Refund approved for the late order.",
    "refund approved for the late order.",
    "refund approved for the late order.   ",
    "REFUND declined, write to help@example.com about it.",
    "The débutante asked for a gift receipt.",
    "Café order left at the door.",
    "cafe order left at the door.",
    None,
]
# Each search, as pseudogate takes it and as the server itself would write it on the raw text:
# pseudogate reads ILIKE on MySQL and MariaDB as LOWER(column) LIKE LOWER(pattern).
COLLATION_SEARCHES = [
    ("note LIKE '%Refund%'", "note LIKE '%Refund%'"),
    ("note LIKE '%refund%'", "note LIKE '%refund%'"),
    ("note LIKE '%REFUND%'", "note LIKE '%REFUND%'"),
    ("note NOT LIKE '%refund%'", "note NOT LIKE '%refund%'"),
    ("note ILIKE '%Refund%'", "LOWER(note) LIKE LOWER('%Refund%')"),
    ("note LIKE '%debut%'", "note LIKE '%debut%'"),
    ("note LIKE '%café%'", "note LIKE '%café%'"),
    ("note LIKE '%order%'", "note LIKE '%order%'"),
]


@pytest.fixture
def notes_server(request) -> MySQLServer:
    """The MySQL or MariaDB server the test's notes_table serves the notes from."""
    return request.getfixturevalue(f"{request.node.callspec.params['notes_table']}_shop")


@pytest.mark.parametrize("notes_table", ["mysql", "mariadb"], indirect=True)
@pytest.mark.parametrize(
    ("note_type", "products"),
    [
        ("MEDIUMTEXT", ("MySQL", "MariaDB")),  # the server's default: utf8mb4_0900_ai_ci, utf8mb4_general_ci
        ("MEDIUMTEXT COLLATE utf8mb4_bin", ("MySQL", "MariaDB")),
        ("MEDIUMTEXT COLLATE utf8mb4_0900_as_ci", ("MySQL",)),
        ("MEDIUMTEXT COLLATE utf8mb4_0900_as_cs", ("MySQL",)),
        ("VARCHAR(200) CHARACTER SET latin1", ("MySQL", "MariaDB")),  # latin1_swedish_ci
    ],
    ids=["default", "bin", "as-ci", "as-cs", "latin1"],
)
def test_a_mysql_search_counts_what_the_servers_own_like_counts_on_the_raw_text(
    notes_table, notes_server, note_type, products
):
    # The plan: MySQL's LIKE follows the column collation, case- and accent-insensitive by default.
    if notes_server.product not in products:
        pytest.skip(f"{notes_server.product} has no such collation")
    gateway = notes_table(COLLATION_NOTES, note_type=note_type)
    for search, raw in COLLATION_SEARCHES:
        found = count(gateway, f"SELECT count(*) FROM notes WHERE {search}")
        assert found == mysql_count(notes_server, raw), search


@pytest.mark.parametrize("notes_table", ["mysql", "mariadb"], indirect=True)
def test_the_default_collation_matches_refund_in_any_case_and_debut_in_debutante(notes_table):
    # On utf8mb4_0900_ai_ci and utf8mb4_general_ci: the four refund notes, and the accent ignored.
    gateway = notes_table(COLLATION_NOTES)
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%Refund%'") == 4
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%debut%'") == 1
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%café%'") == 2
    # The digests are bound as %s, each other % in the statement doubled, as PyMySQL fills them.
    reply = gateway.run_query("SELECT '100%' AS share, count(*) AS n FROM notes WHERE note LIKE '%Refund%'")
    assert table_rows(reply) == [["100%", "4"]]


@pytest.mark.parametrize("notes_table", ["mysql", "mariadb"], indirect=True)
def test_a_collation_changed_while_pseudogate_runs_counts_as_the_server_after_a_reload(notes_table, notes_server):
    gateway = notes_table(COLLATION_NOTES)
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%Refund%'") == 4
    conn = notes_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("ALTER TABLE search_run.notes MODIFY note MEDIUMTEXT COLLATE utf8mb4_bin")
    finally:
        conn.close()
    gateway.refresh.reload()
    # utf8mb4_bin compares exactly: "Refund approved ..." alone.
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%Refund%'") == 1


@pytest.mark.parametrize("notes_table", ["mysql", "mariadb"], indirect=True)
def test_a_latin1_columns_digests_are_md5_of_its_latin1_bytes(notes_table, monkeypatch):
    # The plan: a latin1 column's digests match. The database computes both queries' digests.
    gateway = notes_table(COLLATION_NOTES, note_type="VARCHAR(200) CHARACTER SET latin1")
    sent = watch(gateway, monkeypatch)
    assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%café%'") == 2
    matched = ["Café order left at the door.", "cafe order left at the door."]
    assert sent[1][1] == (("", *sorted(hashlib.md5(text.encode("latin-1")).hexdigest() for text in matched)),)


@pytest.mark.parametrize("notes_table", ["mysql", "mariadb"], indirect=True)
def test_a_mysql_error_that_quotes_a_searchs_digests_comes_back_without_its_details(notes_table, notes_server):
    # The second query writes the digests of the matched raw texts into the statement, and an
    # out-of-range error quotes the expression that failed. The checks refuse arithmetic on
    # cleaned text, so the expression goes to the backend as one the checks missed would.
    gateway = notes_table(COLLATION_NOTES)
    query = rewrite("SELECT id FROM notes WHERE note LIKE '%refund%'", gateway.catalog, max_rows=10,
                    search_words=gateway.search, searchable=gateway.searchable)  # fmt: skip
    digest = hashlib.md5(COLLATION_NOTES[0].encode()).hexdigest()
    test = re.compile(r"\((MD5\(\S+\) IN \(:pseudogate_digests_1\))\)")
    assert test.search(query.sql)
    past_the_check = replace(
        query, sql=test.sub(r"(CAST(\1 AS UNSIGNED) - 2 > 0)", query.sql), digests=(("", digest),)
    )
    with pytest.raises(DatabaseError) as rejected:
        gateway.backend.execute(past_the_check, gateway.key, 10)
    assert str(rejected.value) == (
        f"{notes_server.product} error 1690 (details withheld because they quote the SQL of a keyword search)."
    )


@pytest.fixture
def latin1_postgres(postgres_demo):
    """A scratch Postgres database whose encoding is LATIN1, holding the made-up notes in
    public.notes, readable by the reader role; its DSN for that role."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    database, reader = sql.Identifier("search_run_latin1"), sql.Identifier(READER_ROLE)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(database))
        conn.execute(
            sql.SQL("CREATE DATABASE {} ENCODING 'LATIN1' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0").format(database)
        )
    with psycopg.connect(make_conninfo(POSTGRES_DSN, dbname="search_run_latin1"), autocommit=True) as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, note TEXT)")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO notes VALUES (%s, %s)", list(enumerate(COLLATION_NOTES, 1)))
        conn.execute(sql.SQL("GRANT SELECT ON notes TO {}").format(reader))
    yield make_conninfo(postgres_demo, dbname="search_run_latin1")
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(database))


def test_a_search_in_a_latin1_postgres_database_counts_as_postgres_does(latin1_postgres, monkeypatch):
    # The plan named md5(convert_to(note, 'UTF8')) for a database that is not UTF8; both queries
    # compute md5(note) on the database's own bytes instead, so the digests agree without it.
    gateway = open_gateway("postgres", latin1_postgres, monkeypatch=monkeypatch)
    try:
        sent = watch(gateway, monkeypatch)
        # LIKE keeps case: Café alone. ILIKE folds the C, and keeps the accent, as Postgres does.
        assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%Café%'") == 1
        assert count(gateway, "SELECT count(*) FROM notes WHERE note ILIKE '%café%'") == 1
        assert count(gateway, "SELECT count(*) FROM notes WHERE note LIKE '%refund%'") == 2
    finally:
        _close(gateway)
    assert sent[1][1] == (("", hashlib.md5("Café order left at the door.".encode("latin-1")).hexdigest()),)


# ---- Checks that still come first -------------------------------------------------------------


def test_a_typed_personal_value_beside_a_search_is_refused_before_the_database(shop, monkeypatch):
    sent = watch(shop, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        shop.run_query("SELECT note, 'kenji.bauer@example.com' AS guess FROM support_notes WHERE note ILIKE '%parcel%'")
    assert refusal.value.reason == "typed-value"
    assert sent == []


# ---- The audit log -----------------------------------------------------------------------------


def test_the_audit_line_holds_the_first_query_and_no_digest(shop_source, tmp_path, monkeypatch):
    log = tmp_path / "audit.jsonl"
    gateway = open_gateway(*shop_source, "--audit-log", str(log), monkeypatch=monkeypatch)
    try:
        gateway.run_query("SELECT id FROM support_notes WHERE note ILIKE '%refund%'")
    finally:
        _close(gateway)
    [line] = log.read_text(encoding="utf-8").splitlines()
    entry = json.loads(line)
    assert entry["outcome"] == "ok" and entry["rows"] == 1
    [first] = entry["search_sql"]
    q = "`" if shop_source[0] == "mysql" else '"'
    assert first.startswith(f"SELECT DISTINCT {q}note{q}, MD5({q}note{q}) FROM ")
    assert "MD5(note)" in entry["rewritten_sql"].replace(q, "")
    assert not DIGEST.search(line)
    assert "approved by the shop team" not in line  # note 5's text


# ---- Fail closed -------------------------------------------------------------------------------


def test_a_text_too_long_to_clean_refuses_the_search(notes_table, monkeypatch):
    gateway = notes_table([*PROBE_NOTES, "refund " * 30_000])  # 210,000 characters
    sent = watch(gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query("SELECT count(*) FROM notes WHERE note ILIKE '%refund%'")
    assert refusal.value.reason == "search-too-long"
    assert str(refusal.value) == (
        f"A search on note matches cleaned text, and note in {TABLE[gateway.catalog.dialect]} holds a text of over "
        "200,000 characters, which pseudogate does not clean. Answer without the search."
    )
    assert len(sent) == 1


def test_a_cleaning_failure_withholds_the_result(shop, monkeypatch):
    cleaner = shop.cleaner or shop.column_cleaner

    def fails(value):
        raise RuntimeError("the model stopped")

    monkeypatch.setattr(cleaner, "clean_value", fails)
    sent = watch(shop, monkeypatch)
    with pytest.raises(GatewayError) as withheld:
        shop.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
    assert str(withheld.value) == (
        "The result was withheld because pseudogate could not clean the free text a search reads. Ask the person "
        "running pseudogate to check it."
    )
    assert len(sent) == 1


def test_a_search_still_cleaning_at_query_timeout_is_stopped(shop, monkeypatch):
    # The plan bounds a search's cleaning; until texts are cleaned ahead, query_timeout bounds it.
    monkeypatch.setattr(shop.backend, "timeout", 0.0)
    sent = watch(shop, monkeypatch)
    with pytest.raises(GatewayError) as stopped:
        shop.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
    assert stopped.value.sqlstate == "57014"
    assert str(stopped.value).startswith("The search on note was stopped after 0 s: it had cleaned 0 of the 5 ")
    assert len(sent) == 1


def test_a_first_query_stopped_at_query_timeout_says_what_would_answer(shop, monkeypatch):
    # From the review: filters, aggregating or a smaller LIMIT would not change that read.
    execute = shop.backend.execute

    def stops_the_read(query, *rest):
        if query.sql.startswith("SELECT DISTINCT"):
            raise QueryTimeout(shop.backend.timeout)
        return execute(query, *rest)

    monkeypatch.setattr(shop.backend, "execute", stops_the_read)
    with pytest.raises(GatewayError) as stopped:
        shop.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
    assert stopped.value.sqlstate == "57014"
    assert str(stopped.value) == (
        f"The search on note was stopped after {shop.backend.timeout:g} s while it read the different texts in note, "
        "which a search cleans before it matches. Answer without the search, or ask the person running pseudogate "
        "to raise query_timeout."
    )


# ---- A Postgres client ------------------------------------------------------------------------


def test_a_postgres_client_is_told_the_note_was_matched_after_cleaning(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    endpoint = serve_pg(gateway)
    notices = []
    try:
        with endpoint.connect() as conn:
            conn.add_notice_handler(lambda diag: notices.append((diag.severity, diag.sqlstate, diag.message_primary)))
            found = conn.execute("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'").fetchall()
            conn.execute("SELECT count(*) FROM support_notes").fetchall()  # no search, so no notice
    finally:
        endpoint.server.close()
        gateway.backend.close()
    assert found == [(1,)]
    assert notices == [("NOTICE", "00000", REPLY_LINE)]


def test_a_describe_of_a_search_statement_reads_no_text(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    endpoint = serve_pg(gateway)
    sent = watch(gateway, monkeypatch)
    try:
        fields = described_types(endpoint, "SELECT id, note FROM support_notes WHERE note ILIKE '%refund%'")
    finally:
        endpoint.server.close()
        gateway.backend.close()
    assert [name for name, _ in fields] == ["id", "note"]
    # The statement alone, with LIMIT 0 and only the digest no text has: no first query read the notes.
    [(statement, digests)] = sent
    assert not statement.startswith("SELECT DISTINCT")
    assert digests == (("",),)


# ---- Turning search off -----------------------------------------------------------------------


def shop_with(lines: str, demo_duckdb, tmp_path, monkeypatch):
    """The demo shop on DuckDB, with ``lines`` added to its config."""
    config = tmp_path / "pseudogate.yaml"
    config.write_text(DEMO_CONFIG.read_text(encoding="utf-8") + lines, encoding="utf-8")
    for beside in DEMO_CONFIG.parent.glob("manifest.json"):
        shutil.copy(beside, tmp_path)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "test-key-for-search-run-0123456789")
    args = ["--duckdb", str(demo_duckdb), "--config", str(config), "--detected-file", str(tmp_path / "d.yaml")]
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()
    return gateway


def test_search_false_marks_no_column_and_refuses_a_search(demo_duckdb, tmp_path, monkeypatch):
    gateway = shop_with("search: false\n", demo_duckdb, tmp_path, monkeypatch)
    try:
        told = [gateway.schema(), gateway.list_tables(), gateway.describe_table("support_notes")]
        told += [build_server(gateway).instructions, *tool_descriptions(gateway).values()]
        sent = watch(gateway, monkeypatch)
        with pytest.raises(GatewayError) as search:
            gateway.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
        with pytest.raises(GatewayError) as other:
            gateway.run_query("SELECT count(*) FROM support_notes WHERE length(note) > 40")
    finally:
        _close(gateway)
    assert not [text for text in told if "searchable" in text]
    assert (search.value.reason, str(search.value)) == (
        "free-text",
        "note is text that pseudogate cleans after the query runs, and the person running pseudogate turned keyword "
        "search off for it. " + HELD.split(" cleans after the query runs. ", 1)[1],
    )
    assert str(other.value) == HELD
    assert sent == []


def test_a_list_of_columns_runs_a_search_on_those_alone(demo_duckdb, tmp_path, monkeypatch):
    listed = shop_with("search: [support_notes.note]\n", demo_duckdb, tmp_path, monkeypatch)
    try:
        found = count(listed, "SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
        marked = listed.schema()
        with pytest.raises(GatewayError) as other:
            listed.run_query("SELECT count(*) FROM support_notes WHERE length(note) > 40")
    finally:
        _close(listed)
    assert found == 1
    assert "searchable" in marked
    assert str(other.value) == SEARCHABLE
    elsewhere = shop_with("search: [customers.full_name]\n", demo_duckdb, tmp_path, monkeypatch)
    try:
        with pytest.raises(GatewayError) as unlisted:
            elsewhere.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
        unmarked = elsewhere.schema()
    finally:
        _close(elsewhere)
    assert unlisted.value.reason == "free-text"
    assert "searchable" not in unmarked


def test_the_columns_a_search_runs_on_are_marked_where_the_agent_reads_them(shop):
    assert "note (detected by values); searchable: note" in shop.list_tables()
    described = {row[0]: row[2] for row in table_rows(shop.describe_table("support_notes").split("\n\n")[0])}
    assert described["note"].endswith(", searchable")
    assert "tokens-inside searchable" in shop.schema()
    assert "note ILIKE '%refund%'" in build_server(shop).instructions
    assert "searched with column ILIKE '%word%'" in tool_descriptions(shop)["run_query"]
