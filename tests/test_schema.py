"""The compact schema call.

Intent: schema-one-call. One call returns table names, column names and types, token
kinds, primary keys and foreign keys, and any table note, with no sample rows.
The server supplies a separate value-free catalog at startup. A result that omits
a foreign key the catalog holds fails.
"""

from __future__ import annotations

import pytest
from conftest import CUSTOMER_COUNT, DETECTED_FILE, ORDER_DATES, STATUS_VALUES, TEST_KEY, open_gateway

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.gateway import Gateway
from pseudogate.server import SELF_CONTAINED_CHARS, instructions, tool_descriptions
from pseudogate.tokens import TokenKey

FOREIGN_KEY = "fk:clinic.patients.id"
# The total of the first order in src/pseudogate/demo/shop.sql. describe_table returns it in a sample row.
SAMPLE_TOTAL = "158.21"
# The customers table note in src/pseudogate/demo/manifest.json.
CUSTOMERS_NOTE = "People who bought from the shop, one row each."


def _catalog() -> Catalog:
    patients = Table("clinic", "patients", [Column("id", "VARCHAR", primary=True)])
    visits = Table(
        "clinic",
        "visits",
        [
            Column("patient_id", "VARCHAR", primary=True, references=("clinic", "patients", "id")),
            Column("email", "VARCHAR", kind="EMAIL"),
            Column("reason", "VARCHAR"),
        ],
        description="One row per visit.",
    )
    return Catalog("postgres", [patients, visits], ["clinic"])


def test_schema_includes_every_foreign_key_the_catalog_holds():
    text = Gateway(None, _catalog(), TokenKey(b"k" * 32)).schema()
    visits = next(line for line in text.splitlines() if line.startswith("clinic.visits("))

    assert FOREIGN_KEY in visits
    assert "patient_id varchar pk " + FOREIGN_KEY in visits
    assert "email varchar token:EMAIL" in visits
    assert "One row per visit." in visits
    assert "Sample rows" not in text


def test_demo_shop_schema_has_keys_and_notes_and_no_sample_rows(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    text = gateway.schema()
    customers = next(line for line in text.splitlines() if line.startswith("main.customers("))

    assert "full_name varchar token:PERSON" in customers
    assert "id integer pk" in customers
    assert CUSTOMERS_NOTE in customers
    assert SAMPLE_TOTAL not in text
    assert SAMPLE_TOTAL in gateway.describe_table("orders")
    assert "tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE)" in gateway.list_tables()
    gateway.backend.close()


def test_instructions_start_with_the_supplied_catalog():
    shop = instructions("duckdb", demo="shop")
    clinic = instructions("duckdb", demo="clinic", phi=True)

    assert shop.startswith("pseudogate gives read-only SQL access to its demo shop on DuckDB. The data is made up. Use supplied catalog.")
    assert "Use supplied catalog." in shop[:SELF_CONTAINED_CHARS]
    assert "schema(search='order')" in shop[:1024]
    assert "which statuses count toward revenue" in shop[:1024]
    assert "schema(search=['order','customer'])" in shop[:1024]
    assert "group by category to check them" in shop[:1024]
    assert "Use supplied catalog." in clinic[:SELF_CONTAINED_CHARS]


@pytest.mark.parametrize("phi", [False, True])
def test_discovery_guidance_for_large_catalogs_and_follow_ups(phi):
    text = instructions("postgres", phi=phi)
    assert "Use supplied catalog." in text[:SELF_CONTAINED_CHARS]
    assert "schema(search=['order','customer'])" in text[:1024]
    assert 'You can tell the user: "' in text[:SELF_CONTAINED_CHARS]
    assert len(text.split("\n\n")[0]) <= SELF_CONTAINED_CHARS
    assert "Reuse the catalog" in text and "schema(catalog=true)" in text
    assert "ask which definition to use or state the filters with the answer" in text[:2048]
    assert "which statuses count toward revenue" in text[:2048]
    assert "offer a supported alternative" in text[:2048]
    assert "schema(search='order')" in text[:2048]
    assert "LEFT JOIN" in text[:2048] and "filters in ON" in text[:2048]
    if not phi:
        assert "Rank by measures, never by tokens." in text[:2048]
        assert "keep all categories by default" in text[:2048]
        assert "An IN filter excludes every unlisted category" in text[:2048]
        assert "it measures addresses, not domains" in text[:2048]
    assert "Start with schema, then run_query" not in text


def test_table_listing_distinguishes_join_keys_from_sample_rows():
    routes = tool_descriptions(None)
    assert "describe_table for keys" in routes["list_tables"]
    assert "primary and foreign key columns" in routes["describe_table"]
    assert "No sample rows" in routes["schema"]
    assert "Call it before run_query" not in routes["schema"]


# Comments on shop.sql columns, typed from that file. customers.email has none.
CITY_COMMENT = "City from the shipping address, as the shopper typed it."
SIGNUP_COMMENT = "Day the shopper created an account."
DBT_EMAIL_NOTE = "Email address the customer signed up with."  # src/pseudogate/demo/manifest.json


def test_a_column_comment_from_the_database_appears_in_schema(gateway):
    """Intent: descriptions raise SQL agents' accuracy, so schema shows each column's comment (DuckDB and Postgres)."""
    line = next(l for l in gateway.schema().splitlines() if ".customers(" in l)

    assert f'"{CITY_COMMENT}"' in line
    assert f'"{SIGNUP_COMMENT}"' in line
    assert "\n" not in line


def test_a_dbt_description_does_not_replace_a_database_comment(backend_source, monkeypatch, tmp_path):
    """Intent: precedence as BigQuery descriptions have it: a dbt description fills only an empty one."""
    from conftest import open_gateway
    from pseudogate.demo import DEMO_CONFIG

    manifest = DEMO_CONFIG.parent / "manifest.json"
    gateway = open_gateway(*backend_source, "--dbt-manifest", str(manifest), monkeypatch=monkeypatch)
    try:
        line = next(l for l in gateway.schema().splitlines() if ".customers(" in l)
        assert f'"{CITY_COMMENT}"' in line
        assert "City of the shipping address." not in line
        assert f'"{DBT_EMAIL_NOTE}"' in line
    finally:
        gateway.backend.close()


def test_a_column_note_is_cut_at_120_characters_on_one_line():
    long_note = "word " * 60 + "\nsecond line"
    table = Table("main", "t", [Column("a", "VARCHAR", description=long_note), Column("b", "INTEGER")])
    text = Gateway(None, Catalog("duckdb", [table], ["main"]), TokenKey(b"k" * 32)).schema()

    assert len(text.splitlines()) == 1
    note = text.split('"')[1]
    assert len(note) == 120 and note.endswith("...")
    assert '..., b integer)' not in text and '...", b integer)' in text


def test_a_column_note_goes_through_the_free_text_cleaner():
    class Masker:
        def clean_text(self, text):
            return text.replace("jo@example.com", "EMAIL_0123456789abcdef")

    table = Table("main", "t", [Column("a", "VARCHAR", description="Ask jo@example.com first.")])
    gateway = Gateway(None, Catalog("duckdb", [table], ["main"]), TokenKey(b"k" * 32), cleaner=Masker())

    assert 'a varchar "Ask EMAIL_0123456789abcdef first."' in gateway.schema()


# Value hints. Intent (the approved plan for value hints, from one agent session on the demo shop):
# WHERE status = 'Shipped' returned 0 rows while 22 orders are stored as shipped, and "orders in
# the last 30 days" returned 0 because the data ends 2025-11-07. schema shows a short text
# column's values and a date column's range, only for columns that come back as stored.
# The values and dates are typed from src/pseudogate/demo/shop.sql and clinic.sql.
CITY_VALUES = "values:Brookside|Fairview|Hillcrest|Lakeview|Milltown|Oakdale|Riverton|Springfield"
NOTE_COMMENT = "Free text a support agent wrote about the shopper."  # shop.sql's comment on support_notes.note


def _line(text: str, table: str) -> str:
    return next(line for line in text.splitlines() if f".{table}(" in line)


def _types(gateway) -> tuple[str, str]:
    """How schema writes a text type and a timestamp type on this database."""
    if gateway.catalog.dialect == "duckdb":
        return "varchar", "timestamp"
    return "charactervarying", "timestampwithouttimezone"


def test_schema_shows_the_order_statuses_and_the_date_the_orders_end(gateway):
    text_type, _ = _types(gateway)
    orders = _line(gateway.schema(), "orders")

    assert f"status {text_type} {STATUS_VALUES} " in orders
    assert f"ordered_on date {ORDER_DATES} " in orders


def test_a_token_column_and_a_free_text_column_get_no_hint(backend_source, monkeypatch, detector):
    """Intent (the approved plan): on the demo shop, customers.email and support_notes.note get no
    hint. Its emails are too many and its notes too long for a list in any case, so the two tests
    after this one check the rules themselves."""
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)  # value detection finds the free text
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    try:
        text_type, _ = _types(gateway)
        text = gateway.schema()
        customers = _line(text, "customers")
        assert f'email {text_type} token:EMAIL part-off:email_domain "{DBT_EMAIL_NOTE}"' in customers
        assert f"city {text_type} {CITY_VALUES} " in customers  # the table's hints were read
        assert f'note {text_type} tokens-inside searchable "{NOTE_COMMENT}"' in _line(text, "support_notes")
    finally:
        gateway.backend.close()


def test_a_token_column_with_three_short_values_still_gets_none(tmp_path, monkeypatch):
    """Intent: never a hint for a token column, whose list would show its raw values."""
    import duckdb

    from pseudogate.demo import SHOP_SQL

    emails = ["ana.farah@example.com", "kenji.bauer@example.com", "lena.okafor@example.com"]
    path = tmp_path / "shop.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
        con.execute("CREATE TABLE members (id INTEGER, email VARCHAR)")
        con.executemany("INSERT INTO members VALUES (?, ?)", list(enumerate(emails, 1)))
    gateway = open_gateway("duckdb", str(path), monkeypatch=monkeypatch)
    try:
        text = gateway.schema()
        assert _line(text, "members") == "main.members(id integer, email varchar token:EMAIL part-off:email_domain)"
        assert not any(email in text for email in emails)
    finally:
        gateway.backend.close()


def test_a_hidden_column_with_three_short_values_gets_none(tmp_path, monkeypatch):
    """Intent: never a hint for a hidden column, whose list would show the secrets the owner hid.
    The keys are made up."""
    import duckdb

    keys = ["demo-key-1a2b", "demo-key-3c4d", "demo-key-5e6f"]
    path = tmp_path / "apps.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE apps (id INTEGER, plan VARCHAR, api_key VARCHAR)")
        con.executemany("INSERT INTO apps VALUES (?, ?, ?)", [(1, "free", keys[0]), (2, "team", keys[1]), (3, "team", keys[2])])
    gateway = open_gateway("duckdb", str(path), monkeypatch=monkeypatch)
    try:
        text = gateway.schema()
        # plan's values show that the table's hints were read.
        assert _line(text, "apps") == "main.apps(id integer, plan varchar values:free|team, api_key varchar hidden)"
        assert not any(key in text for key in keys)
    finally:
        gateway.backend.close()


def test_a_column_cleaned_as_free_text_is_never_given_a_hint():
    """Intent: never a hint for a column cleaned as free text. Through the gateway the reply's
    cleaning would drop such a list as well, so the rule is checked here on its own."""
    from pseudogate.hints import shape

    assert shape(Column("note", "VARCHAR", clean_text=True), phi=False) is None
    assert shape(Column("note", "VARCHAR"), phi=False) == "values"


def _config(tmp_path, extra: str):
    """The demo shop's config with ``extra`` lines added."""
    from pseudogate.demo import DEMO_CONFIG

    text = DEMO_CONFIG.read_text(encoding="utf-8").replace(
        "dbt_manifest: manifest.json", f"dbt_manifest: {DEMO_CONFIG.parent / 'manifest.json'}"
    )
    path = tmp_path / "pseudogate.yaml"
    path.write_text(text + extra, encoding="utf-8")
    return path


def test_strict_mode_makes_the_status_a_token_with_no_values(demo_duckdb, monkeypatch, tmp_path):
    gateway = open_gateway("duckdb", str(demo_duckdb), "--config", str(_config(tmp_path, "strict: true\n")), monkeypatch=monkeypatch)
    try:
        orders = _line(gateway.schema(), "orders")
        assert 'status varchar token:TEXT "shipped, delivered or returned."' in orders
        assert f"ordered_on date {ORDER_DATES} " in orders  # strict leaves dates as stored
    finally:
        gateway.backend.close()


def test_value_hints_false_in_the_config_turns_them_off(demo_duckdb, monkeypatch, tmp_path):
    gateway = open_gateway(
        "duckdb", str(demo_duckdb), "--config", str(_config(tmp_path, "value_hints: false\n")), monkeypatch=monkeypatch
    )
    try:
        text = gateway.schema()
        assert gateway.hints is None
        assert "values:" not in text and "range:" not in text
        assert f'"{CITY_COMMENT}"' in text
    finally:
        gateway.backend.close()


def test_value_hints_takes_only_true_or_false(tmp_path):
    from pseudogate.config import load_settings

    with pytest.raises(ValueError, match="value_hints must be true or false"):
        load_settings(_config(tmp_path, "value_hints: sometimes\n"))
    assert load_settings(_config(tmp_path, "value_hints: false\n")).value_hints is False


def test_phi_mode_shows_hints_only_for_columns_served_unchanged(clinic_source, monkeypatch):
    from test_phi import open_clinic

    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    try:
        assert gateway.hints.join(10)
        text_type, timestamp = _types(gateway)
        text = gateway.schema()
        patients = _line(text, "patients")
        assert f"state {text_type} values:DC|MA|NY|OR|VT|WY, " in patients  # listed as public
        assert f"specialty {text_type} values:cardiology|'family medicine'|pulmonology " in _line(text, "providers")
        visits = _line(text, "visits")
        assert f"reason_code {text_type} values:I50.9|J44.9|J45.909|R07.9|Z00.00 " in visits
        # Sex holds two short values and dates hold ranges, but PHI mode withholds sex and keeps
        # only the year of a date, so none of them gets a hint.
        assert f"sex {text_type} withheld, " in patients
        assert f"admit_date {timestamp} year, " in visits
        assert "range:" not in text
    finally:
        gateway.backend.close()


def test_startup_does_not_wait_and_a_table_shows_hints_once_all_are_read(demo_duckdb, monkeypatch):
    """Intent: hints are read after startup in the background, so startup never waits, and a table
    shows none until all of its are read."""
    import threading

    from pseudogate.backends import DuckDBBackend
    from pseudogate.cli import build_gateway, parse_args
    from pseudogate.demo import DEMO_CONFIG

    reached, release = threading.Event(), threading.Event()
    threads = set()
    read = DuckDBBackend.hint_rows

    def held(self, sql, rows):
        threads.add(threading.current_thread().name)
        if '"status"' in sql:  # orders' last hint; its ordered_on range is read before it
            reached.set()
            release.wait(10)
        return read(self, sql, rows)

    monkeypatch.setattr(DuckDBBackend, "hint_rows", held)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(
        parse_args(["--duckdb", str(demo_duckdb), "--config", str(DEMO_CONFIG), "--detected-file", str(DETECTED_FILE[0])])
    )
    try:
        assert reached.wait(10)
        text = gateway.schema()
        assert f"city varchar {CITY_VALUES} " in _line(text, "customers")
        orders = _line(text, "orders")
        assert "range:" not in orders and "values:" not in orders
    finally:
        release.set()
    assert gateway.hints.join(10)
    orders = _line(gateway.schema(), "orders")
    assert ORDER_DATES in orders and STATUS_VALUES in orders
    # Hints are read once the value scan, which runs without the presidio extra too, ends.
    assert threads == {"pseudogate-value-scan"}
    gateway.backend.close()


def test_a_hint_the_reply_cleaning_would_change_is_left_out(demo_duckdb, monkeypatch):
    """Intent: hints go through the reply's cleaning; a list it would change is not shown at all."""

    class Masker:
        """Stands in for a cleaner that finds Milltown to be personal data."""

        def clean_text(self, text):
            return text.replace("Milltown", "PERSON_0123456789abcdef")

    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    try:
        gateway.cleaner = Masker()
        text = gateway.schema()
        assert f'city varchar "{CITY_COMMENT}"' in _line(text, "customers")
        assert "PERSON_0123456789abcdef" not in text
        assert STATUS_VALUES in _line(text, "orders")
    finally:
        gateway.backend.close()



# Runs for several seconds on DuckDB unless something stops it, so a lost time limit fails the
# test below instead of hanging it.
LONG_SUM = "SELECT sum(i) FROM range(10000000000) t(i)"


def test_a_hint_query_past_its_time_limit_stops_and_the_next_one_runs(demo_duckdb, monkeypatch):
    """Intent: one bounded query per column, so a slow column cannot hold the others."""
    import time

    from pseudogate import backends
    from pseudogate.backends import DatabaseError, DuckDBBackend

    monkeypatch.setattr(backends, "HINT_SECONDS", 0.2)
    backend = DuckDBBackend(str(demo_duckdb))
    try:
        started = time.monotonic()
        with pytest.raises(DatabaseError, match="Interrupted"):
            backend.hint_rows(LONG_SUM, 1)
        assert time.monotonic() - started < 3
        assert backend.hint_rows("SELECT 42", 1) == [(42,)]
    finally:
        backend.close()


def test_a_hint_query_stops_at_query_timeout_when_that_is_shorter(demo_duckdb):
    """Intent: one bounded query per column, and query_timeout stops every query pseudogate
    sends, a hint query included."""
    import time

    from pseudogate.backends import DatabaseError, DuckDBBackend

    backend = DuckDBBackend(str(demo_duckdb), timeout=0.2)
    try:
        started = time.monotonic()
        with pytest.raises(DatabaseError, match="Interrupted"):
            backend.hint_rows(LONG_SUM, 1)
        assert time.monotonic() - started < 3
    finally:
        backend.close()


def test_closing_while_a_hint_query_runs_waits_for_it(demo_duckdb):
    """Bug fixed with value hints: closing DuckDB while a hint query ran in the background raised
    "connection is busy" instead of closing."""
    import threading
    import time

    from pseudogate.backends import DuckDBBackend

    running = threading.Event()

    def slow(value):
        running.set()
        time.sleep(0.5)  # the query is still running when close is called
        return value

    backend = DuckDBBackend(str(demo_duckdb))
    backend._con.create_function("slow", slow, ["INTEGER"], "INTEGER")
    found = []
    reader = threading.Thread(target=lambda: found.append(backend.hint_rows("SELECT slow(42)", 1)))
    reader.start()
    assert running.wait(10)
    backend.close()
    reader.join(10)
    assert found == [[(42,)]]


def test_an_agent_query_does_not_wait_behind_a_hint_query(demo_duckdb):
    """Decision on review: hint queries run on a connection of their own, so an agent's query
    never waits behind one."""
    import threading

    from pseudogate.backends import DuckDBBackend
    from pseudogate.rewrite import Rewritten

    running, release, finished = threading.Event(), threading.Event(), threading.Event()

    def held(value):
        running.set()
        release.wait(10)
        finished.set()
        return value

    backend = DuckDBBackend(str(demo_duckdb))
    backend._con.create_function("held", held, ["INTEGER"], "INTEGER")
    found = []
    reader = threading.Thread(target=lambda: found.append(backend.hint_rows("SELECT held(42)", 1)))
    reader.start()
    try:
        assert running.wait(10)
        result = backend.execute(Rewritten("SELECT count(*) FROM customers", [], False), TokenKey(TEST_KEY.encode()), 5)
        assert result.rows == [(CUSTOMER_COUNT,)]
        assert not finished.is_set()  # answered while the hint query still ran
    finally:
        release.set()
        reader.join(10)
        backend.close()
    assert found == [[(42,)]]


def test_postgres_hint_queries_run_on_a_connection_of_their_own(postgres_demo):
    """Decision on review: hint queries run on a connection of their own, so an agent's query
    never waits behind one."""
    from pseudogate.backends import PostgresBackend
    from pseudogate.rewrite import Rewritten

    backend = PostgresBackend(postgres_demo)
    try:
        [(hint_pid,)] = backend.hint_rows("SELECT pg_backend_pid()", 1)
        agent = backend.execute(Rewritten("SELECT pg_backend_pid()", [], False), TokenKey(TEST_KEY.encode()), 5)
        assert agent.rows != [(hint_pid,)]
    finally:
        backend.close()


@pytest.mark.parametrize(
    ("query_timeout", "hint_limit", "agent_limit"),
    [
        (30, "5s", "30s"),  # the default query_timeout: hints stop sooner
        (2, "2s", "2s"),  # a shorter query_timeout stops hints too
    ],
)
def test_a_postgres_hint_query_has_its_own_time_limit_and_agent_queries_keep_theirs(
    postgres_demo, query_timeout, hint_limit, agent_limit
):
    """Intent: one bounded query per column; the bound is the hint's alone, never past
    query_timeout, and an agent's query keeps query_timeout."""
    from pseudogate.backends import PostgresBackend
    from pseudogate.rewrite import Rewritten

    backend = PostgresBackend(postgres_demo, timeout=query_timeout)
    try:
        assert backend.hint_rows("SHOW statement_timeout", 1) == [(hint_limit,)]
        result = backend.execute(Rewritten("SHOW statement_timeout", [], False), TokenKey(TEST_KEY.encode()), 5)
        assert result.rows == [(agent_limit,)]
    finally:
        backend.close()
