"""The MySQL and MariaDB backend.

The server tests run when PSEUDOGATE_TEST_MYSQL_URL or PSEUDOGATE_TEST_MARIADB_URL names a
throwaway database as root of its server; conftest.py says what its fixtures create and drop.
One test sets the server's global sql_mode and puts it back, two create and drop the tables
pseudogate_badges and pseudogate_deaths, and one adds a column email to orders and drops it.
The refusal tests at the end need no mysql_server.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import replace

import duckdb
import pytest

from pseudogate.backends import DatabaseError, MySQLBackend, QueryTimeout
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG
from pseudogate.detect import detect_columns
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.labels import apply_labels, labels_from_config, read_dbt_manifest
from pseudogate.refresh import Refresh, Rules
from pseudogate.refusal import Refused
from pseudogate.reveal import look_up
from pseudogate.rewrite import Rewritten, rewrite
from pseudogate.tokens import TokenKey

from conftest import (
    DETECTED_FILE,
    JOIN_OF_FIVE,
    MYSQL_POWERFUL_USERS,
    MYSQL_READER,
    MYSQL_SHOP_TABLES,
    ORDER_COUNT,
    ORDER_DATES,
    SIGNUPS_FROM_CUSTOMERS,
    STATUS_VALUES,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    in_background,
    open_gateway,
    stopped_after,
    table_rows,
    wait_until_running,
)

def mysql_gateway(url: str, *, secret: bytes = TEST_KEY.encode(), timeout: float | None = None) -> Gateway:
    """A gateway over the MySQL demo shop, built as serving it would: the user check, the demo's
    labels and descriptions, name detection, keys and the catalog reload, which tests call
    instead of starting its timer."""
    settings = load_settings(DEMO_CONFIG)
    backend = MySQLBackend(url, timeout=timeout or settings.query_timeout)
    public = labels_from_config({k: "PII" for k in settings.public}, "public")
    try:
        backend.refuse_powerful_role()
        catalog = backend.load_catalog(settings.schemas)
        docs = read_dbt_manifest(settings.dbt_manifest) if settings.dbt_manifest else None
        labels = labels_from_config(settings.personal) + (docs.labels if docs else [])
        apply_labels(catalog.tables, labels, docs)
        detect_columns(catalog.tables, public, "names", settings.strict)
        backend.load_keys(catalog)
    except BaseException:
        backend.close()
        raise
    gateway = Gateway(backend, catalog, TokenKey(secret), max_rows=settings.max_rows)
    rules = Rules(
        settings.schemas, labels_from_config(settings.personal), public, "names", settings.strict, settings.dbt_manifest
    )
    gateway.refresh = Refresh(gateway, rules, settings.refresh_minutes)
    return gateway


@pytest.fixture
def gateway(mysql_server):
    gateway = mysql_gateway(mysql_server.url(MYSQL_READER))
    yield gateway
    gateway.backend.close()


@pytest.fixture
def duckdb_gateway(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def test_the_mysql_shop_holds_the_same_rows_as_shop_sql(mysql_server, demo_duckdb):
    """The goal: CI loads the demo shop into MySQL as a copy of shop.sql."""
    conn = mysql_server.admin()
    try:
        with duckdb.connect(str(demo_duckdb), read_only=True) as kept:
            for table in MYSQL_SHOP_TABLES:
                with conn.cursor() as cursor:
                    cursor.execute(f"SELECT * FROM {table} ORDER BY 1, 2")
                    copied = list(cursor.fetchall())
                assert copied == kept.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall(), table
    finally:
        conn.close()


def test_run_query_returns_tokens_for_customers_email(gateway):
    """The goal: run_query returns tokens for customers.email."""
    reply = gateway.run_query(f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}")
    assert table_rows(reply) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]
    assert TOP_CUSTOMER["email"] not in reply


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, full_name, email, phone, birth_date, city FROM customers ORDER BY id",
        "SELECT email, signed_up_on, source FROM newsletter_signups",
        "SELECT c.full_name, count(*) AS orders FROM customers c JOIN orders o ON o.customer_id = c.id GROUP BY c.full_name",
    ],
)
def test_a_value_gives_the_same_token_as_on_duckdb(gateway, duckdb_gateway, sql):
    """The goal: a value gives the same token as on DuckDB and Postgres with the same key; a test compares.
    Customer 40's phone is NULL and stays NULL. A token cannot be sorted on, so rows are compared in any order."""
    served = gateway.query(sql, "run_query")
    assert sorted(served.rows, key=repr) == sorted(duckdb_gateway.query(sql, "run_query").rows, key=repr)
    if "phone" in sql:
        assert [row[3] for row in served.rows if row[0] == 40] == [None]
        assert [row[2] for row in served.rows if row[0] == TOP_CUSTOMER["id"]] == [
            expected_token("EMAIL", TOP_CUSTOMER["email"])
        ]


def test_a_join_on_email_tokens_finds_the_signups_from_customers(gateway):
    """Tokens of one value match across tables, so a join on them counts as on the raw values."""
    reply = gateway.run_query("SELECT count(*) FROM newsletter_signups n JOIN customers c ON c.email = n.email")
    assert table_rows(reply) == [[str(SIGNUPS_FROM_CUSTOMERS)]]


def test_reveal_finds_the_value_behind_a_token(mysql_server, gateway):
    """Intent: the plan's token lookup, pseudogate reveal: the database computes each value's token
    from the key's pads and returns the value whose token matches, as the text it hashed."""
    found = look_up(gateway.backend, gateway.catalog, gateway.key, expected_token("EMAIL", TOP_CUSTOMER["email"]))
    assert (found.values, found.where) == ([TOP_CUSTOMER["email"]], f"{mysql_server.database}.customers.email")


@pytest.mark.parametrize("key_bytes", [32, 100])
def test_tokens_hold_for_a_key_of_any_bytes(mysql_server, key_bytes):
    """A key from random bytes, as pseudogate draws when none is set, puts bytes over 0x7f in the pads;
    one over 64 bytes is hashed first. The token stays the HMAC of the value."""
    secret = secrets.token_bytes(key_bytes)
    gateway = mysql_gateway(mysql_server.url(MYSQL_READER), secret=secret)
    try:
        rows = gateway.query(f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}", "run_query").rows
    finally:
        gateway.backend.close()
    digest = hmac.new(secret, TOP_CUSTOMER["email"].encode(), hashlib.sha256).hexdigest()
    assert rows == [(f"EMAIL_{digest[:16]}",)]


def test_a_binary_column_is_hashed_from_its_stored_bytes(mysql_server):
    """Bytes that are not UTF-8 do not survive a conversion to it: MySQL makes them NULL and MariaDB
    '?', so two badges would share a token. The token is the HMAC of the stored bytes instead."""
    badges = [(1, b"\x00\xff\x10"), (2, b"\x00\xfe\x10"), (3, None)]
    conn = mysql_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE pseudogate_badges (id INTEGER PRIMARY KEY, badge VARBINARY(16))")
            cursor.executemany("INSERT INTO pseudogate_badges VALUES (%s, %s)", badges)
        gateway = mysql_gateway(mysql_server.url(MYSQL_READER))
        try:
            table = gateway.catalog.find("pseudogate_badges")
            next(c for c in table.columns if c.name == "badge").kind = "BADGE"
            rows = gateway.query("SELECT id, badge FROM pseudogate_badges ORDER BY id", "run_query").rows
        finally:
            gateway.backend.close()
    finally:
        with conn.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS pseudogate_badges")
        conn.close()
    secret = TEST_KEY.encode()
    assert rows == [
        (number, None if badge is None else "BADGE_" + hmac.new(secret, badge, hashlib.sha256).hexdigest()[:16])
        for number, badge in badges
    ]


def test_text_that_spells_a_pad_name_or_holds_a_percent_comes_back_as_written(gateway):
    """The pads are bound where the SQL names them, never inside a literal, and PyMySQL's % filling
    leaves the client's % alone."""
    rows = gateway.query(
        f"SELECT email, ':pseudogate_ipad' AS spelled, '100%' AS share FROM customers "
        f"WHERE city LIKE '%{TOP_CUSTOMER['city'][1:]}' AND id = {TOP_CUSTOMER['id']}",
        "run_query",
    ).rows
    assert rows == [(expected_token("EMAIL", TOP_CUSTOMER["email"]), ":pseudogate_ipad", "100%")]


def test_a_server_sql_mode_that_reads_sql_differently_changes_no_token(mysql_server):
    """ANSI quotes, || and no backslash escapes, or MariaDB's ORACLE mode, where CONCAT skips a NULL,
    would turn the NULL phone into a token and change what a literal holds."""
    modes = "ORACLE,NO_BACKSLASH_ESCAPES" if mysql_server.product == "MariaDB" else "ANSI,NO_BACKSLASH_ESCAPES"
    conn = mysql_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT @@GLOBAL.sql_mode")
            (before,) = cursor.fetchone()
            cursor.execute("SET GLOBAL sql_mode = %s", [modes])
        try:
            gateway = mysql_gateway(mysql_server.url(MYSQL_READER))
        finally:
            with conn.cursor() as cursor:
                cursor.execute("SET GLOBAL sql_mode = %s", [before])
        try:
            rows = gateway.query(
                f"SELECT id, email, phone, 'back\\\\slash' AS text FROM customers "
                f"WHERE id IN ({TOP_CUSTOMER['id']}, 40) ORDER BY id",
                "run_query",
            ).rows
        finally:
            gateway.backend.close()
    finally:
        conn.close()
    assert rows == [
        (TOP_CUSTOMER["id"], expected_token("EMAIL", TOP_CUSTOMER["email"]), expected_token("PHONE", TOP_CUSTOMER["phone"]), "back\\slash"),
        (40, expected_token("EMAIL", "jonas.novak@example.com"), None, "back\\slash"),
    ]


@pytest.mark.parametrize("user", ["root", *MYSQL_POWERFUL_USERS])
def test_a_user_that_can_reach_server_files_or_settings_is_refused(mysql_server, user):
    """The goal: refuse to serve as root or a user holding SUPER or FILE, as Postgres refuses a superuser."""
    url = mysql_server.admin_url if user == "root" else mysql_server.url(user)
    why = "it is root" if user == "root" else MYSQL_POWERFUL_USERS[user]
    with pytest.raises(RuntimeError) as refused:
        mysql_gateway(url)
    assert str(refused.value) == (
        f"refusing to connect to {mysql_server.product} as {user}: {why}, so it can read or write files on the "
        "database server or change its settings. Connect as a user that can only SELECT the tables you serve."
    )


def test_a_query_past_the_time_limit_is_stopped_and_the_next_one_answers(mysql_server):
    """The goal: the query time limit maps to max_execution_time (MySQL) or max_statement_time (MariaDB)."""
    gateway = mysql_gateway(mysql_server.url(MYSQL_READER), timeout=1)
    started = time.monotonic()
    join = in_background(gateway.run_query, JOIN_OF_FIVE)
    wait_until_running(gateway.backend)
    count = in_background(gateway.run_query, "SELECT count(*) FROM orders")
    stopped = join.exception(timeout=1 + 2)
    stopped_at = time.monotonic() - started
    answered = count.result(timeout=1 + 2)
    gateway.backend.close()
    assert isinstance(stopped, GatewayError) and str(stopped) == stopped_after(1)
    assert stopped_at < 1 + 2
    assert table_rows(answered) == [[str(ORDER_COUNT)]]


def test_a_time_limit_under_a_microsecond_still_stops_a_query(mysql_server, gateway):
    """MariaDB keeps max_statement_time in whole microseconds and reads 0 as no limit, so a limit
    under a microsecond would have let the query run with none."""
    backend = MySQLBackend(mysql_server.url(MYSQL_READER), timeout=1e-7)
    query = rewrite(JOIN_OF_FIVE, gateway.catalog, max_rows=10)
    stopped = in_background(backend.execute, query, TokenKey(TEST_KEY.encode()), 10).exception(timeout=3)
    backend.close()
    assert isinstance(stopped, QueryTimeout)


def test_schema_lists_the_shop_from_information_schema(mysql_server, gateway):
    """The goal: catalog columns from information_schema, with the tables' comments and keys."""
    lines = [line for line in gateway.schema().splitlines() if "(" in line.split(" ")[0]]  # tables, not notes
    db = mysql_server.database
    assert [line.split("(")[0] for line in lines] == [f"{db}.{table}" for table in sorted(MYSQL_SHOP_TABLES)]
    assert lines[0].startswith(
        f'{db}.customers(id int pk "Customer number, used by orders.customer_id.", '
        'full_name varchar token:PERSON "First and last name.", '
        'email varchar token:EMAIL part-off:email_domain "Email address the customer signed up with.", '
        'phone varchar token:PHONE "Phone number.", birth_date date token:DATE part-off:birth_date_year "Date of birth.", '
        'city varchar "City from the shipping address, as the shopper typed it.", '
        'signed_up_on date "Day the shopper created an account.")'
    )
    assert 'total decimal "Order total in dollars."' in lines[2]


def test_a_misspelled_column_is_answered_with_the_tables_columns(mysql_server, gateway):
    """MySQL's unknown-column error gets the answer every backend gives: the table and its columns."""
    with pytest.raises(GatewayError) as answer:
        gateway.run_query("SELECT c.emial FROM customers c")
    assert str(answer.value) == (
        f"The database rejected the query. Column emial is not in {mysql_server.database}.customers. "
        "Its columns: id, full_name, email, phone, birth_date, city, signed_up_on. The closest matches: email."
    )


def orders_line(gateway: Gateway, db: str) -> str:
    return next(line for line in gateway.schema().splitlines() if line.startswith(f"{db}.orders("))


def test_a_column_added_to_orders_after_startup_is_served_as_tokens_after_a_reload_and_leaves_once_dropped(
    mysql_server, gateway, caplog
):
    """The catalog-refresh goal on MySQL and MariaDB: a column named email added to orders after
    startup comes back as EMAIL tokens after a reload, and once dropped it leaves schema. The
    reload reads information_schema again, as startup did."""
    db = mysql_server.database
    conn = mysql_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("ALTER TABLE orders ADD COLUMN email VARCHAR(100) DEFAULT %s", [TOP_CUSTOMER["email"]])
        try:
            with caplog.at_level(logging.INFO, logger="pseudogate"):
                added = gateway.refresh.reload()
            rows = table_rows(gateway.run_query("SELECT id, email FROM orders WHERE id = 1000"))
            with_email = orders_line(gateway, db)
        finally:
            with conn.cursor() as cursor:
                cursor.execute("ALTER TABLE orders DROP COLUMN email")
        dropped = gateway.refresh.reload()
    finally:
        conn.close()
    assert (added.added_columns, dropped.dropped_columns) == ([f"{db}.orders.email"], [f"{db}.orders.email"])
    assert rows == [["1000", expected_token("EMAIL", TOP_CUSTOMER["email"])]]
    assert "email varchar token:EMAIL" in with_email
    assert "email" not in orders_line(gateway, db)
    assert f"catalog read again: added columns {db}.orders.email" in caplog.text
    assert TOP_CUSTOMER["email"] not in caplog.text


def test_a_newest_sample_reads_the_last_orders_by_primary_key(gateway):
    """From the review of the catalog refresh part: a catalog read checks a column again while its
    samples hold no text, on the newest rows by primary key, where a column a migration added gets
    its first values; the spread sample sorts the whole table by RAND(), at every read."""
    orders = next(table for table in gateway.catalog.tables if table.name == "orders")
    rows = gateway.backend.sample(orders, ["id"], 5, newest=True)
    last = 1000 + ORDER_COUNT - 1  # shop.mysql.sql numbers the orders from 1000
    assert [number for (number,) in rows] == list(range(last, last - 5, -1))


def test_a_syntax_error_never_quotes_the_sql_that_holds_the_pads(gateway):
    """A MySQL syntax error quotes the statement after the mistake, where PyMySQL wrote the pads; the
    key must never reach a reply."""
    query = rewrite("SELECT email FROM customers", gateway.catalog, max_rows=10)
    broken = replace(query, sql=query.sql.replace("SELECT email FROM (", "SELECT email email email FROM (", 1))
    with pytest.raises(DatabaseError) as rejected:
        gateway.backend.execute(broken, gateway.key, 10)
    message = str(rejected.value)
    assert message.startswith("You have an error in your SQL syntax")
    assert "_binary" not in message and "near" not in message


@pytest.mark.parametrize(
    "expression",
    [
        "CAST(email AS UNSIGNED) - 1",
        "(email + 1e308) * 10",
        # The server cuts its message at 511 characters. 350 characters in front of the token's
        # expression put the cut inside the first pad, where TokenKey.appears_in cannot see it.
        f"CAST(CONCAT('{'a' * 350}', email) AS UNSIGNED) - 1",
    ],
)
def test_an_error_that_quotes_the_token_sql_never_shows_a_pad(mysql_server, gateway, expression):
    """An out-of-range error, BIGINT UNSIGNED or DOUBLE, quotes the expression that failed, and over a
    token column that expression holds the pads in hex. The key must never reach a reply. The query
    check refuses a cast or arithmetic on a token column, so the expression goes to the backend as
    one the check missed would."""
    query = rewrite("SELECT email FROM customers", gateway.catalog, max_rows=10)
    past_the_check = replace(query, sql=query.sql.replace("SELECT email FROM (", f"SELECT {expression} FROM (", 1))
    with pytest.raises(DatabaseError) as rejected:
        gateway.backend.execute(past_the_check, gateway.key, 10)
    assert str(rejected.value) == (
        f"{mysql_server.product} error 1690 (details withheld because they quote the SQL that computes tokens). "
        "Token columns hold text, so a cast or arithmetic on one is a likely cause."
    )


def test_the_mysql_clinic_holds_the_same_rows_as_clinic_sql(mysql_server, request, clinic_duckdb):
    """The MySQL setup work: PHI mode is tested on a MySQL copy of the clinic, clinic.mysql.sql."""
    import pymysql

    from pseudogate.backends import mysql_connect_args

    url = request.getfixturevalue("mariadb_clinic" if mysql_server.product == "MariaDB" else "mysql_clinic")
    conn = pymysql.connect(**{**mysql_connect_args(mysql_server.admin_url), "database": mysql_connect_args(url)["database"]})
    try:
        with duckdb.connect(str(clinic_duckdb), read_only=True) as kept:
            tables = [row[0] for row in kept.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall()]
            assert len(tables) == 7
            for table in tables:
                with conn.cursor() as cursor:
                    cursor.execute(f"SELECT * FROM {table} ORDER BY 1")
                    copied = [tuple(_json_read(value) for value in row) for row in cursor.fetchall()]
                stored = [tuple(_json_read(value) for value in row) for row in kept.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()]
                assert copied == stored, table
    finally:
        conn.close()


def _json_read(value):
    """A JSON document as the object it holds, since MySQL stores JSON in a form of its own; other values as they are."""
    import json

    if isinstance(value, str) and value.startswith("{"):
        return json.loads(value)
    return value


def test_schema_shows_the_clinics_foreign_keys_and_comments(mysql_server, request, monkeypatch, tmp_path):
    """The MySQL setup work: primary and foreign keys and column comments from information_schema."""
    from pseudogate.cli import build_gateway, parse_args

    url = request.getfixturevalue("mariadb_clinic" if mysql_server.product == "MariaDB" else "mysql_clinic")
    db = f"{mysql_server.database}_clinic"
    config = tmp_path / "pseudogate.yaml"
    config.write_text("value_hints: false\n", encoding="utf-8")  # so each key follows its column's type
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--mysql", url, "--config", str(config), "--detected-file", str(DETECTED_FILE[0])]))
    try:
        visits = next(line for line in gateway.schema().splitlines() if line.startswith(f"{db}.visits("))
    finally:
        gateway.backend.close()
    assert visits.startswith(f"{db}.visits(id varchar pk, patient_id varchar fk:{db}.patients.id, provider_id varchar fk:{db}.providers.id, ")
    assert 'reason_code varchar "Short code for the reason for the visit."' in visits


def test_schema_shows_the_shops_status_values_and_order_dates(mysql_server, monkeypatch):
    """Intent (value hints): schema shows a short text column's values and a date column's range, as on DuckDB."""
    gateway = open_gateway("mysql", mysql_server.url(MYSQL_READER), monkeypatch=monkeypatch)
    try:
        orders = next(line for line in gateway.schema().splitlines() if ".orders(" in line)
    finally:
        gateway.backend.close()
    assert f"ordered_on date {ORDER_DATES}" in orders
    assert f"status varchar {STATUS_VALUES}" in orders


def test_hint_queries_run_on_a_connection_of_their_own(mysql_server):
    """The MySQL setup work: hint queries run on a read-only connection of their own, so an agent's
    query never waits behind one."""
    backend = MySQLBackend(mysql_server.url(MYSQL_READER))
    try:
        # MariaDB 10.6 names the setting tx_read_only, a name MySQL 8 dropped.
        read_only_setting = "tx_read_only" if mysql_server.product == "MariaDB" else "transaction_read_only"
        [(hint_connection, read_only)] = backend.hint_rows(f"SELECT CONNECTION_ID(), @@SESSION.{read_only_setting}", 1)
        agent = backend.execute(Rewritten("SELECT CONNECTION_ID()", [], False), TokenKey(TEST_KEY.encode()), 5)
    finally:
        backend.close()
    assert agent.rows != [(hint_connection,)]
    assert read_only == 1


@pytest.mark.parametrize(
    ("query_timeout", "hint_seconds", "agent_seconds"),
    [
        (30, 5, 30),  # the default query_timeout: hints stop sooner, at HINT_SECONDS
        (2, 2, 2),  # a shorter query_timeout stops hints too
    ],
)
def test_a_hint_query_has_its_own_time_limit_and_agent_queries_keep_theirs(mysql_server, query_timeout, hint_seconds, agent_seconds):
    """The MySQL setup work: hint queries stop at min(HINT_SECONDS, query_timeout); an agent's query keeps query_timeout."""
    backend = MySQLBackend(mysql_server.url(MYSQL_READER), timeout=query_timeout)
    # MariaDB keeps the limit in seconds, MySQL in milliseconds.
    limit = "@@SESSION.max_statement_time" if mysql_server.product == "MariaDB" else "@@SESSION.max_execution_time / 1000"
    try:
        [(hint_limit,)] = backend.hint_rows(f"SELECT {limit}", 1)
        agent = backend.execute(Rewritten(f"SELECT {limit}", [], False), TokenKey(TEST_KEY.encode()), 5)
    finally:
        backend.close()
    assert float(hint_limit) == hint_seconds
    assert [float(value) for (value,) in agent.rows] == [agent_seconds]


def test_a_hint_query_past_its_limit_is_stopped_while_an_agent_query_answers(mysql_server):
    """The MySQL setup work: a hint query past its limit is stopped, and an agent's query answers while it runs."""
    backend =MySQLBackend(mysql_server.url(MYSQL_READER), timeout=1)
    started = time.monotonic()
    hint = in_background(backend.hint_rows, JOIN_OF_FIVE, 1)
    wait_until_running(backend, lock="_hint_lock")
    try:
        agent = backend.execute(Rewritten("SELECT count(*) FROM orders", [], False), TokenKey(TEST_KEY.encode()), 5)
        assert not hint.done()  # answered while the hint query still ran
        stopped = hint.exception(timeout=1 + 2)
        stopped_at = time.monotonic() - started
    finally:
        backend.close()
    assert agent.rows == [(ORDER_COUNT,)]
    assert isinstance(stopped, DatabaseError)
    assert stopped_at < 1 + 2


def test_a_mysql_session_uses_tls_when_the_server_offers_it(mysql_shop):
    """Review of the MySQL setup work: the mysql extra needs a PyMySQL that uses TLS when the server
    offers it, as MySQL 8.4 does, so queries and the pads in their statement text are not sent in
    plain text. (MariaDB 10.6 offers no TLS until it is given a certificate.)"""
    backend = MySQLBackend(mysql_shop.url(MYSQL_READER))
    try:
        result = backend.execute(Rewritten("SHOW SESSION STATUS LIKE 'Ssl_cipher'", [], False), TokenKey(TEST_KEY.encode()), 5)
    finally:
        backend.close()
    [(name, cipher)] = result.rows
    assert name == "Ssl_cipher"
    assert cipher != ""


def test_phi_mode_groups_a_year_column_as_a_date_column(mysql_server, monkeypatch):
    """The MySQL setup work: PHI mode's year change in the MySQL dialect, for MySQL's YEAR type, which
    holds a number: a year 90 or more years back is grouped, as in a date column."""
    import datetime

    from pseudogate.cli import build_gateway, parse_args

    conn = mysql_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE pseudogate_deaths (id INTEGER PRIMARY KEY, death_year YEAR)")
            cursor.executemany("INSERT INTO pseudogate_deaths VALUES (%s, %s)", [(1, 1934), (2, 1990), (3, None)])
        monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
        gateway = build_gateway(parse_args(["--mysql", mysql_server.url(MYSQL_READER), "--phi", "--detected-file", str(DETECTED_FILE[0])]))
        try:
            gateway.phi.today = lambda: datetime.date(2026, 12, 21)  # 1936 and earlier are 90 or more years back
            rows = table_rows(gateway.run_query("SELECT death_year FROM pseudogate_deaths"))
        finally:
            gateway.backend.close()
    finally:
        with conn.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS pseudogate_deaths")
        conn.close()
    assert sorted(rows) == [["1936 or earlier"], ["1990"], ["NULL"]]  # id holds stand-ins, so no ORDER BY id


# No server from here on: the parser refuses these before any database sees them.

SHOP = Catalog(
    "mysql",
    [
        Table(schema="shop", name="customers", columns=[Column(name="id", type="int"), Column(name="email", type="varchar", kind="EMAIL")]),
        Table(schema="shop", name="orders", columns=[Column(name="id", type="int"), Column(name="total", type="decimal")]),
    ],
    search_schemas=["shop"],
)
READ_ONLY = "pseudogate is read-only: only SELECT queries run. Writes, SELECT INTO, row locks and commands are refused."


@pytest.mark.parametrize(
    "sql, reason, message",
    [
        ("SELECT LOAD_FILE('/etc/hostname')", "function", "Function LOAD_FILE() is not available through pseudogate."),
        ("SELECT SLEEP(5)", "function", "Function SLEEP() is not available through pseudogate."),
        ("SELECT BENCHMARK(100000000, MD5(email)) FROM customers", "function", "Function BENCHMARK() is not available"),
        ("SELECT @total", "variable", "User variables such as @total are not available through pseudogate"),
        ("SELECT @n := count(*) FROM orders", "variable", "User variables such as @n are not available"),
        ("SELECT @@secure_file_priv", "variable", "System variables such as @@secure_file_priv are not available"),
        ("SELECT id INTO @first FROM orders LIMIT 1", "read-only", READ_ONLY),
        ("SELECT email FROM customers INTO OUTFILE '/tmp/emails.txt'", "read-only", READ_ONLY),
        ("SELECT email INTO DUMPFILE '/tmp/email.bin' FROM customers LIMIT 1", "read-only", READ_ONLY),
        ("HANDLER customers OPEN", "read-only", READ_ONLY),
        ("DO SLEEP(5)", "read-only", READ_ONLY),
        ("SELECT /*+ MAX_EXECUTION_TIME(0) */ count(*) FROM orders", "hint", "Optimizer hints (/*+ ... */) are not accepted"),
    ],
)
def test_mysql_calls_that_reach_files_time_or_state_are_refused(sql, reason, message):
    """The goal: refusals for LOAD_FILE, SLEEP, BENCHMARK, user variables, INTO OUTFILE and HANDLER.
    An optimizer hint is refused because MAX_EXECUTION_TIME(0) or SET_VAR would lift the time limit."""
    with pytest.raises(Refused) as refused:
        rewrite(sql, SHOP, max_rows=10)
    assert refused.value.reason == reason
    assert refused.value.message.startswith(message)


def test_an_executable_comment_is_not_passed_on():
    """MySQL runs SQL written inside /*! ... */, which would get past every check."""
    query = rewrite("SELECT id /*!, SLEEP(5) */ FROM orders", SHOP, max_rows=10)
    assert query.sql == "SELECT id FROM (SELECT `id`, `total` FROM `shop`.`orders`) AS orders LIMIT 11"
