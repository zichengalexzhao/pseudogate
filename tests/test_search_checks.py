"""Keyword searches on cleaned text: the shapes the SQL checks find, and the refusal of every other.

Intent: from the plan for keyword search on cleaned text, the step that teaches the SQL checks to
find a search. The checks take column ILIKE, LIKE, NOT ILIKE or NOT LIKE with one quoted pattern
holding % at both ends and no other wildcard, on a cleaned text column read straight from its
table in the same SELECT, in WHERE, JOIN ON, CASE WHEN or an aggregate's FILTER, with a term the
search word list accepts, and return each such search on the rewritten query. Outside PHI mode
the gateway runs such a search on every database (tests/test_search_run.py, tests/test_bigquery.py);
in PHI mode, where a later step of the plan runs it, the gateway refuses a query holding one with
the refusal it gave before, so nothing reaches the database. Every other search shape is refused with reason search-term,
whose message says what to send and never repeats the term, and other matchers keep their
earlier refusal. No refused query reaches the database, on any database pseudogate serves.

The demo shop is served as on a plain install, where fixed patterns mark support_notes.note as
cleaned text; PHI mode runs on the demo clinic with a stand-in for its model.
"""

from __future__ import annotations

from dataclasses import dataclass

import shutil
from pathlib import Path

import psycopg
import pytest
from conftest import open_gateway, table_rows, watch_database
from test_free_text import KENJI_EMAIL
from test_json_columns import json_table, serve
from test_pg_endpoint import serve as serve_pg
from test_phi_text import Marks, _phi_gateway

from pseudogate.cli import _close
from pseudogate.demo import CLINIC_CONFIG, DEMO_CONFIG, build_demo_duckdb
from pseudogate.gateway import GatewayError
from pseudogate.rewrite import rewrite
from pseudogate.server import tool_descriptions

DATABASES = ("duckdb", "postgres", "mysql")  # MySQL and MariaDB share one dialect

# What a query reading support_notes.note's text got before searches were found, as main gave it
# for note ILIKE '%refund%'. Where keyword search is off, a filter on the column gets it word for word.
HELD = (
    "note is text or JSON that pseudogate cleans after the query runs. It can be selected, grouped by, "
    "counted and checked for NULL, and substr(column, start, length) as an item of the outermost select "
    "list reads a piece of its cleaned text; nothing else is run on it, because a filter, sort, join or "
    "function would read the text before it is cleaned."
)
# What a filter or function on note gets where searches run: the same, naming the search it can take.
SEARCHABLE = (
    "note is text or JSON that pseudogate cleans after the query runs. It can be selected, grouped by, "
    "counted and checked for NULL, substr(column, start, length) as an item of the outermost select list "
    "reads a piece of its cleaned text, and a keyword search such as note ILIKE '%word%' in WHERE, JOIN ON, "
    "CASE WHEN or an aggregate's FILTER is matched on its cleaned text; nothing else is run on it, because a "
    "filter, sort, join or function would read the text before it is cleaned."
)
# The same for the demo clinic's notes in PHI mode, as main gave it for notes ILIKE '%family%'.
PHI_HELD = HELD.replace("note is", "notes is").replace("pseudogate cleans", "PHI mode cleans")


def send(name: str = "note", database: str = "duckdb") -> str:
    """The way forward every shape refusal on the column the SQL calls ``name`` ends with. MySQL
    and MariaDB have no aggregate FILTER."""
    places = "WHERE, JOIN ON or CASE WHEN" if database == "mysql" else "WHERE, JOIN ON, CASE WHEN or an aggregate's FILTER"
    return (
        f"Send a search on it as {name} ILIKE '%word%', or LIKE, NOT ILIKE or NOT LIKE, with one quoted pattern "
        f"holding % at both ends and no other wildcard, in {places}."
    )


def every(sql: str) -> dict[str, str]:
    return dict.fromkeys(DATABASES, sql)


@dataclass(frozen=True)
class Accepted:
    id: str
    sql: dict[str, str]  # by database, where it is written alike or at all
    searches: list[tuple[str, bool, bool]]  # each search's term, NOT, and ILIKE rather than LIKE


ACCEPTED = [
    Accepted("where-ilike", every("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'"),
             [("refund", False, True)]),
    Accepted("where-not-ilike", every("SELECT count(*) FROM support_notes WHERE note NOT ILIKE '%refund%'"),
             [("refund", True, True)]),
    Accepted("where-like", every("SELECT id FROM support_notes WHERE note LIKE '%parcel%'"), [("parcel", False, False)]),
    Accepted("where-not-like", every("SELECT id FROM support_notes WHERE note NOT LIKE '%parcel%'"),
             [("parcel", True, False)]),
    Accepted("join-on", every("SELECT c.city FROM customers c JOIN support_notes s ON s.customer_id = c.id "
                              "AND s.note LIKE '%late parcel%'"), [("late parcel", False, False)]),
    Accepted("case-when", every("SELECT sum(CASE WHEN note LIKE '%refund%' THEN 1 ELSE 0 END) AS refunds "
                                "FROM support_notes"), [("refund", False, False)]),
    Accepted("filter", {"duckdb": "SELECT count(*) FILTER (WHERE note ILIKE '%refund%') AS refunds FROM support_notes",
                        "postgres": "SELECT count(*) FILTER (WHERE note ILIKE '%refund%') AS refunds FROM support_notes"},
             [("refund", False, True)]),
    # The token a labeled column returns for the email address inside note 1.
    Accepted("email-token", every(f"SELECT id FROM support_notes WHERE note LIKE '%{KENJI_EMAIL}%'"),
             [(KENJI_EMAIL, False, False)]),
    # A NOT written before the column stays in the SQL: the search itself is not negated.
    Accepted("joined", every("SELECT id FROM support_notes WHERE note LIKE '%refund%' "
                             "OR (NOT note LIKE '%parcel%' AND customer_id > 3)"),
             [("refund", False, False), ("parcel", False, False)]),
    Accepted("qualified", every("SELECT s.id FROM support_notes AS s WHERE s.note LIKE '%order%'"),
             [("order", False, False)]),
]  # fmt: skip


@pytest.fixture
def shop(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.mark.parametrize("case", ACCEPTED, ids=lambda case: case.id)
def test_each_accepted_search_is_returned_on_the_rewritten_query(shop, case):
    query = rewrite(case.sql["duckdb"], shop.catalog, max_rows=shop.max_rows, search_words=shop.search)
    found = [(s.table.name, s.column.name, s.term, s.negated, s.ilike) for s in query.searches]
    assert found == [("support_notes", "note", *search) for search in case.searches]


@pytest.fixture
def any_shop(shop_source, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    yield gateway, "mysql" if shop_source[0] == "mysql" else shop_source[0]
    gateway.backend.close()


@dataclass(frozen=True)
class Refusal:
    id: str
    sql: dict[str, str]  # by database, where it is written alike or at all
    reason: str = "search-term"
    hidden: str = ""  # the term, or the guess, the message must never show
    way: bool = True  # the message ends with how to send a search
    name: str = "note"  # what the SQL calls the column


# Cases 1 to 10 of the plan, in its order.
REFUSED = [
    # 1. Names: this server finds no names in text, so a name stays in the note as stored.
    Refusal("name", every("SELECT id FROM support_notes WHERE note LIKE '%kenji%'"), hidden="kenji", way=False),
    Refusal("full-name", every("SELECT id FROM support_notes WHERE note LIKE '%Kenji Bauer%'"), hidden="Kenji Bauer",
            way=False),
    Refusal("last-name", every("SELECT count(*) FROM support_notes WHERE note LIKE '%Farah%'"), hidden="Farah",
            way=False),
    # 2. Email addresses and digits: the note holds their tokens, never the raw value.
    Refusal("email", every("SELECT id FROM support_notes WHERE note LIKE '%kenji.bauer@example.com%'"),
            hidden="kenji.bauer@example.com", way=False),
    Refusal("digits", every("SELECT id FROM support_notes WHERE note LIKE '%555-0106%'"), hidden="555-0106", way=False),
    Refusal("order-number", every("SELECT id FROM support_notes WHERE note LIKE '%1004%'"), hidden="1004", way=False),
    # 3. Wildcards inside the term, or % on one side only.
    Refusal("inner-underscore", every("SELECT id FROM support_notes WHERE note LIKE '%ref_nd%'"), hidden="ref_nd"),
    Refusal("inner-percent", every("SELECT id FROM support_notes WHERE note LIKE '%ref%und%'"), hidden="ref%und"),
    Refusal("starts-with", every("SELECT id FROM support_notes WHERE note LIKE 'refund%'"), hidden="refund"),
    Refusal("ends-with", every("SELECT id FROM support_notes WHERE note LIKE '%refund'"), hidden="refund"),
    Refusal("whole-note", every("SELECT id FROM support_notes WHERE note LIKE "
                                "'Refund of order 1004 approved by the shop team.'"), hidden="approved"),
    Refusal("empty-term", every("SELECT id FROM support_notes WHERE note LIKE '%%'")),
    # 4. ESCAPE and COLLATE, on either side, and MySQL's BINARY.
    Refusal("escape", {"duckdb": "SELECT id FROM support_notes WHERE note ILIKE '%refund%' ESCAPE '!'",
                       "postgres": "SELECT id FROM support_notes WHERE note ILIKE '%refund%' ESCAPE '!'",
                       "mysql": "SELECT id FROM support_notes WHERE note LIKE '%refund%' ESCAPE '!'"}, hidden="refund"),
    Refusal("collate-column", {"duckdb": "SELECT id FROM support_notes WHERE note COLLATE nocase LIKE '%refund%'",
                               "postgres": "SELECT id FROM support_notes WHERE note COLLATE \"C\" LIKE '%refund%'",
                               "mysql": "SELECT id FROM support_notes WHERE note COLLATE utf8mb4_bin LIKE '%refund%'"},
            hidden="refund"),
    Refusal("collate-pattern", {"duckdb": "SELECT id FROM support_notes WHERE note LIKE '%refund%' COLLATE nocase",
                                "postgres": "SELECT id FROM support_notes WHERE note LIKE '%refund%' COLLATE \"C\"",
                                "mysql": "SELECT id FROM support_notes WHERE note LIKE '%refund%' COLLATE utf8mb4_bin"},
            hidden="refund"),
    Refusal("binary", {"mysql": "SELECT id FROM support_notes WHERE note LIKE BINARY '%Refund%'"}, hidden="Refund"),
    # 5. A pattern the database would compute.
    Refusal("pipes", {"duckdb": "SELECT id FROM support_notes WHERE note LIKE '%' || 'kenji' || '%'",
                      "postgres": "SELECT id FROM support_notes WHERE note LIKE '%' || 'kenji' || '%'"}, hidden="kenji"),
    Refusal("concat", every("SELECT id FROM support_notes WHERE note LIKE concat('%', 'kenji', '%')"), hidden="kenji"),
    Refusal("lower", every("SELECT id FROM support_notes WHERE note LIKE lower('%KENJI%')"), hidden="kenji"),
    Refusal("column-pattern", every("SELECT s.id FROM support_notes s JOIN customers c ON c.id = s.customer_id "
                                    "WHERE s.note LIKE concat('%', c.full_name, '%')")),
    Refusal("subquery-pattern", every("SELECT id FROM support_notes WHERE note LIKE "
                                      "(SELECT concat('%', full_name, '%') FROM customers WHERE id = 7)")),
    # 6. The column on the right, or one pattern among many.
    Refusal("reversed", every("SELECT id FROM support_notes WHERE '%refund%' LIKE note"), hidden="refund"),
    Refusal("any", {"duckdb": "SELECT id FROM support_notes WHERE note ILIKE ANY (ARRAY['%refund%', '%parcel%'])",
                    "postgres": "SELECT id FROM support_notes WHERE note ILIKE ANY (ARRAY['%refund%', '%parcel%'])"},
            hidden="parcel"),
    Refusal("all", {"postgres": "SELECT id FROM support_notes WHERE note LIKE ALL (ARRAY['%refund%', '%order%'])"},
            hidden="refund"),
    # 7. Other matchers are not searches and keep their refusal.
    Refusal("regexp-matches", {"duckdb": "SELECT id FROM support_notes WHERE regexp_matches(note, 'kenji')"},
            "free-text", "kenji", way=False),
    Refusal("tilde", {"postgres": "SELECT id FROM support_notes WHERE note ~ 'kenji'"}, "free-text", "kenji", way=False),
    Refusal("tilde-star", {"postgres": "SELECT id FROM support_notes WHERE note ~* 'kenji'"}, "free-text", "kenji",
            way=False),
    Refusal("similar-to", {"duckdb": "SELECT id FROM support_notes WHERE note SIMILAR TO '%kenji%'",
                           "postgres": "SELECT id FROM support_notes WHERE note SIMILAR TO '%kenji%'"},
            "free-text", "kenji", way=False),
    Refusal("glob", {"duckdb": "SELECT id FROM support_notes WHERE note GLOB '*kenji*'"}, "free-text", "kenji", way=False),
    Refusal("regexp-like", {"postgres": "SELECT id FROM support_notes WHERE regexp_like(note, 'kenji')",
                            "mysql": "SELECT id FROM support_notes WHERE REGEXP_LIKE(note, 'kenji')"},
            "free-text", "kenji", way=False),
    Refusal("regexp", {"mysql": "SELECT id FROM support_notes WHERE note REGEXP 'kenji'"}, "free-text", "kenji",
            way=False),
    Refusal("strpos", {"duckdb": "SELECT id FROM support_notes WHERE strpos(note, 'kenji') > 0",
                       "postgres": "SELECT id FROM support_notes WHERE strpos(note, 'kenji') > 0"},
            "free-text", "kenji", way=False),
    Refusal("position", every("SELECT id FROM support_notes WHERE position('kenji' IN note) > 0"), "free-text", "kenji",
            way=False),
    Refusal("contains", {"duckdb": "SELECT id FROM support_notes WHERE contains(note, 'kenji')"}, "free-text", "kenji",
            way=False),
    Refusal("locate", {"mysql": "SELECT id FROM support_notes WHERE LOCATE('kenji', note) > 0"}, "free-text", "kenji",
            way=False),
    # Not on the list of functions pseudogate runs, before its use on the note is looked at.
    Refusal("ilike-escape", {"duckdb": "SELECT id FROM support_notes WHERE ilike_escape(note, '%kenji%', '!')"},
            "function", "kenji", way=False),
    # 8. Through another name, or a function of the column.
    Refusal("cte", every("WITH n AS (SELECT note AS body FROM support_notes) SELECT count(*) FROM n "
                         "WHERE body LIKE '%refund%'"), hidden="refund", name="body"),
    Refusal("subquery", every("SELECT count(*) FROM (SELECT note FROM support_notes) n WHERE note LIKE '%refund%'"),
            hidden="refund"),
    Refusal("select-alias", every("SELECT lower(note) AS note FROM support_notes WHERE note LIKE '%refund%'"),
            hidden="refund"),
    Refusal("substr", every("SELECT id FROM support_notes WHERE substr(note, 1, 20) LIKE '%refund%'"), hidden="refund"),
    Refusal("lower-column", every("SELECT id FROM support_notes WHERE lower(note) LIKE '%refund%'"), hidden="refund"),
    # 9. Outside WHERE, JOIN ON, CASE WHEN and FILTER, where its value would be returned or compared.
    Refusal("select-item", every("SELECT note LIKE '%refund%' AS refund FROM support_notes"), hidden="refund"),
    Refusal("order-by", every("SELECT id FROM support_notes ORDER BY note LIKE '%refund%'"), hidden="refund"),
    Refusal("group-by", every("SELECT count(*) FROM support_notes GROUP BY note LIKE '%refund%'"), hidden="refund"),
    Refusal("having", every("SELECT customer_id FROM support_notes GROUP BY customer_id, note "
                            "HAVING note LIKE '%refund%'"), hidden="refund"),
    Refusal("compared", every("SELECT id FROM support_notes WHERE (note LIKE '%refund%') = (customer_id > 3)"),
            hidden="refund"),
    Refusal("case-operand", every("SELECT sum(CASE customer_id > 3 WHEN note LIKE '%refund%' THEN 1 ELSE 0 END) AS n "
                                  "FROM support_notes"), hidden="refund"),
    # 10. Part of a token.
    Refusal("partial-token", every("SELECT id FROM support_notes WHERE note LIKE '%EMAIL_41e2%'"), hidden="41e2"),
    Refusal("token-prefix", every("SELECT id FROM support_notes WHERE note LIKE '%EMAIL_%'"), hidden="EMAIL_%"),
]  # fmt: skip


@pytest.mark.parametrize("case", REFUSED, ids=lambda case: case.id)
def test_every_other_search_shape_is_refused_before_the_database_without_its_term(any_shop, monkeypatch, case):
    gateway, database = any_shop
    if database not in case.sql:
        pytest.skip(f"{database} has no such form")
    sent = watch_database(gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query(case.sql[database])
    message = str(refusal.value)
    assert refusal.value.reason == case.reason, message
    assert sent == []
    if case.hidden:
        assert case.hidden.lower() not in message.lower()
    if case.reason == "search-term":
        assert message.startswith(f"{case.name} is text that pseudogate cleans after the query runs. ")
    assert message.endswith(send(case.name, database)) == case.way, message


@pytest.mark.parametrize("shop_source", ["mysql", "mariadb"], indirect=True)
def test_mysql_and_mariadb_refuse_a_search_in_filter_with_the_case_when_form_and_never_offer_filter(
    any_shop, monkeypatch
):
    # MySQL and MariaDB have no aggregate FILTER: the second query would fail with a syntax error
    # after the first had read and cleaned every text.
    gateway, _ = any_shop
    sent = watch_database(gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query("SELECT count(*) FILTER (WHERE note ILIKE '%refund%') AS refunds FROM support_notes")
    with pytest.raises(GatewayError) as other:
        gateway.run_query("SELECT count(*) FROM support_notes WHERE length(note) > 40")
    assert (refusal.value.reason, str(refusal.value)) == (
        "search-term",
        "note is text that pseudogate cleans after the query runs. MySQL and MariaDB have no aggregate FILTER: count "
        "with CASE WHEN instead, as sum(CASE WHEN note ILIKE '%word%' THEN 1 ELSE 0 END). " + send("note", "mysql"),
    )
    assert sent == []
    assert str(other.value) == SEARCHABLE.replace("JOIN ON, CASE WHEN or an aggregate's FILTER", "JOIN ON or CASE WHEN")
    told = [gateway.list_tables(), tool_descriptions(gateway)["run_query"]]
    assert [("searchable" in text or "ILIKE" in text, "FILTER" in text) for text in told] == [(True, False)] * 2


def test_ilike_escape_keeps_the_text_refusal_once_allowed(shop, monkeypatch):
    # As allow_functions in the config file sets it.
    shop.allow_functions = shop.allow_functions | {"ilike_escape"}
    gateway = shop
    sent = watch_database(gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query("SELECT id FROM support_notes WHERE ilike_escape(note, '%kenji%', '!')")
    assert refusal.value.reason == "free-text"
    assert str(refusal.value) == SEARCHABLE
    assert sent == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM docs WHERE body ILIKE '%billing%'",
        # Any other shape gets the same answer, never an offer of a search that is then refused.
        "SELECT id FROM docs WHERE body::text ILIKE '%billing%'",
        "SELECT id FROM docs WHERE body ILIKE 'billing%'",
        "SELECT id FROM docs WHERE '%billing%' ILIKE body",
    ],
)
def test_a_search_on_a_json_column_says_a_search_runs_only_on_text(tmp_path, monkeypatch, sql):
    # A secret field marks the column on a plain install, as test_json_columns.py shows.
    path = json_table(tmp_path, ['{"service": "billing", "api_key": "q8Lr2mZt7Vb4Nx"}', '{"service": "mail"}'])
    gateway = serve("--duckdb", str(path), monkeypatch=monkeypatch)
    sent = watch_database(gateway, monkeypatch)
    try:
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query(sql)
    finally:
        _close(gateway)
    assert refusal.value.reason == "search-term"
    assert str(refusal.value) == (
        "body holds JSON, which pseudogate cleans after the query runs, and a search runs only on a text column. "
        "Select body whole instead."
    )
    assert sent == []


def owner_config(tmp_path: Path, demo_config: Path) -> Path:
    """A copy of a demo config that lists zorblax, a made-up product name, under search_words."""
    config = tmp_path / "pseudogate.yaml"
    config.write_text(demo_config.read_text() + "search_words: [zorblax]\n")
    for beside in demo_config.parent.glob("manifest.json"):
        shutil.copy(beside, tmp_path)
    return config


def test_a_word_listed_under_search_words_is_a_search_term(shop, demo_duckdb, tmp_path, monkeypatch):
    sql = "SELECT count(*) FROM support_notes WHERE note LIKE '%zorblax%'"
    with pytest.raises(GatewayError) as unlisted:
        shop.run_query(sql)
    listed = serve("--duckdb", str(demo_duckdb), "--config", str(owner_config(tmp_path, DEMO_CONFIG)),
                   monkeypatch=monkeypatch)  # fmt: skip
    sent = watch_database(listed, monkeypatch)
    try:
        query = rewrite(sql, listed.catalog, max_rows=listed.max_rows, search_words=listed.search)
        reply = listed.run_query(sql)
    finally:
        _close(listed)
    assert unlisted.value.reason == "search-term"
    assert [(s.column.name, s.term) for s in query.searches] == [("note", "zorblax")]
    assert table_rows(reply) == [["0"]]  # no demo note names the product
    assert sent and not [sql for sql in sent if "zorblax" in sql.lower()]


def test_a_search_answers_a_postgres_client_and_a_refused_shape_reaches_it_as_42501(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    endpoint = serve_pg(gateway)
    try:
        with endpoint.connect() as conn:
            found = conn.execute("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'").fetchall()
            sent = watch_database(gateway, monkeypatch)
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as shape:
                conn.execute("SELECT count(*) FROM support_notes WHERE note ILIKE 'refund%'")
    finally:
        endpoint.server.close()
        gateway.backend.close()
    assert found == [(1,)]  # note 5, the approved refund
    assert shape.value.sqlstate == "42501"
    assert shape.value.diag.message_primary == (
        "note is text that pseudogate cleans after the query runs. A search pattern needs % at both ends, as a "
        f"search finds its term anywhere in the cleaned text. {send()}"
    )
    assert sent == []


# ---- PHI mode ----------------------------------------------------------------------------------


@pytest.fixture
def clinic(tmp_path, monkeypatch):
    """The demo clinic in PHI mode, where the stand-in model finds the nephew's name in PT-0001's notes."""
    db = build_demo_duckdb(tmp_path / "clinic.duckdb", "clinic")
    gateway = _phi_gateway(db, CLINIC_CONFIG, Marks(Tybalt="PERSON"), tmp_path / "none.yaml", monkeypatch)
    if gateway.scan:
        gateway.scan.join()
    yield gateway
    gateway.backend.close()


def phi_searches(gateway, sql: str) -> list[tuple[str, str, str, bool, bool]]:
    query = rewrite(sql, gateway.catalog, max_rows=gateway.max_rows, phi=gateway.phi, search_words=gateway.search)
    return [(s.table.name, s.column.name, s.term, s.negated, s.ilike) for s in query.searches]


def test_phi_mode_finds_a_search_for_common_words_and_holds_it(clinic, monkeypatch):
    sql = "SELECT count(*) FROM patients WHERE notes ILIKE '%morning calls%'"
    assert phi_searches(clinic, sql) == [("patients", "notes", "morning calls", False, True)]
    sent = watch_database(clinic, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        clinic.run_query(sql)
    assert refusal.value.reason == "phi-text"
    assert str(refusal.value) == PHI_HELD
    assert sent == []


def test_phi_mode_finds_a_search_for_a_stand_in_it_showed_and_holds_it(clinic, monkeypatch):
    notes = [row[0] for row in table_rows(clinic.run_query("SELECT notes FROM patients"))]
    stand_in = clinic.phi.fakes.for_token(clinic.key.token("PERSON", "Tybalt"))
    assert any(f"nephew {stand_in};" in note for note in notes)
    sql = f"SELECT count(*) FROM patients WHERE notes LIKE '%{stand_in}%'"
    assert phi_searches(clinic, sql) == [("patients", "notes", stand_in, False, False)]
    sent = watch_database(clinic, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        clinic.run_query(sql)
    assert refusal.value.reason == "phi-text"
    assert str(refusal.value) == PHI_HELD
    assert sent == []


@pytest.mark.parametrize("term", ["Tybalt", "Quentin Marlowe"])
def test_phi_mode_refuses_a_search_for_a_name_it_never_showed(clinic, monkeypatch, term):
    # Tybalt is the real name in PT-0001's notes; the other was never shown in this run.
    sent = watch_database(clinic, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        clinic.run_query(f"SELECT count(*) FROM patients WHERE notes LIKE '%{term}%'")
    assert refusal.value.reason == "phi-unknown-stand-in"
    assert str(refusal.value) == (
        "The term of a search on notes is neither 1 to 3 common English words nor one of the made-up stand-ins "
        "this server run has shown. Send a stand-in from an earlier result, or common words."
    )
    assert sent == []


def test_phi_mode_refuses_a_search_on_json_and_a_wildcard_term_with_search_term(clinic, monkeypatch):
    sent = watch_database(clinic, monkeypatch)
    with pytest.raises(GatewayError) as on_json:
        clinic.run_query("SELECT count(*) FROM patients WHERE intake ILIKE '%penicillin%'")
    # A refusal naming an example token would be withheld whole, as PHI mode withholds any reply
    # shaped like a token.
    with pytest.raises(GatewayError) as wildcard:
        clinic.run_query("SELECT count(*) FROM patients WHERE notes ILIKE '%PERSON_41e2%'")
    assert (on_json.value.reason, wildcard.value.reason) == ("search-term", "search-term")
    assert str(on_json.value) == (
        "intake holds JSON, which PHI mode cleans after the query runs, and a search runs only on a text column. "
        "Select intake whole instead."
    )
    assert str(wildcard.value) == (
        "notes is text that PHI mode cleans after the query runs. A search pattern holds a term between its two % "
        f"signs, with no % or _ inside it. {send('notes')}"
    )
    assert sent == []


def test_phi_mode_takes_a_word_listed_under_search_words_as_a_search_term(clinic, tmp_path, monkeypatch):
    sql = "SELECT count(*) FROM visits WHERE diagnosis_notes ILIKE '%zorblax%'"
    with pytest.raises(GatewayError) as unlisted:
        clinic.run_query(sql)
    db = build_demo_duckdb(tmp_path / "listed.duckdb", "clinic")
    listed = _phi_gateway(db, owner_config(tmp_path, CLINIC_CONFIG), Marks(), tmp_path / "listed.yaml", monkeypatch)
    sent = watch_database(listed, monkeypatch)
    try:
        assert phi_searches(listed, sql) == [("visits", "diagnosis_notes", "zorblax", False, True)]
        with pytest.raises(GatewayError) as held:
            listed.run_query(sql)
    finally:
        listed.backend.close()
    assert unlisted.value.reason == "phi-unknown-stand-in"
    assert (held.value.reason, str(held.value)) == ("phi-text", PHI_HELD.replace("notes is", "diagnosis_notes is"))
    assert sent == []
