"""The MySQL and MariaDB backend.

The server tests run when PSEUDOGATE_TEST_MYSQL_URL or PSEUDOGATE_TEST_MARIADB_URL names a
throwaway database as root of its server, as mysql://root:password@host:3306/database. The
fixture drops and recreates the demo shop's tables in that database from
src/pseudogate/demo/shop.mysql.sql and creates the users below, which it drops, ending their
connections, when the tests end: a reader that can only SELECT the demo tables, as a deployment
would, and users that hold FILE, SUPER, or FILE through a role, which the backend must refuse.
One test sets the server's global sql_mode and puts it back, and one creates and drops a table
pseudogate_badges. The refusal tests at the end need no server.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass, replace

import duckdb
import pytest

from pseudogate.backends import DatabaseError, MySQLBackend, QueryTimeout, mysql_connect_args
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG, SHOP_MYSQL_SQL
from pseudogate.detect import detect_columns
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.labels import apply_labels, labels_from_config, read_dbt_manifest
from pseudogate.refusal import Refused
from pseudogate.reveal import look_up
from pseudogate.rewrite import Rewritten, rewrite
from pseudogate.tokens import TokenKey

from conftest import (
    JOIN_OF_FIVE,
    ORDER_COUNT,
    SIGNUPS_FROM_CUSTOMERS,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    in_background,
    open_gateway,
    stopped_after,
    table_rows,
    wait_until_running,
)

ADMIN_URLS = {
    "mysql": os.environ.get("PSEUDOGATE_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("PSEUDOGATE_TEST_MARIADB_URL"),
}
PRODUCTS = {"mysql": "MySQL", "mariadb": "MariaDB"}
SHOP_TABLES = ("customers", "orders", "support_notes", "newsletter_signups")
READER = "pseudogate_reader"
FILE_ROLE = "pseudogate_file_role"
# The users the backend must refuse, each with the reason its refusal gives.
# Can write the demo tables, as a careless deployment's user could; the read-only layers must stop it.
WRITER = "pseudogate_writer"
POWERFUL_USERS = {
    "pseudogate_files": "it holds the FILE privilege",
    "pseudogate_super": "it holds the SUPER privilege",
    "pseudogate_role_files": f"it holds the FILE privilege through the role {FILE_ROLE}",
}
PASSWORD = secrets.token_urlsafe(24)  # made for each run, for the users the fixture creates


@dataclass
class Server:
    product: str  # MySQL or MariaDB, as the backend names it
    admin_url: str
    database: str

    def url(self, user: str) -> str:
        args = mysql_connect_args(self.admin_url)
        return f"mysql://{user}:{PASSWORD}@{args['host']}:{args['port']}/{self.database}"

    def admin(self):
        import pymysql

        return pymysql.connect(**mysql_connect_args(self.admin_url), autocommit=True)


@pytest.fixture(scope="session", params=["mysql", "mariadb"])
def server(request):
    admin_url = ADMIN_URLS[request.param]
    if not admin_url:
        variable = "PSEUDOGATE_TEST_MYSQL_URL" if request.param == "mysql" else "PSEUDOGATE_TEST_MARIADB_URL"
        pytest.skip(f"set {variable} to run the {PRODUCTS[request.param]} tests")
    pytest.importorskip("pymysql")
    database = mysql_connect_args(admin_url)["database"]
    found = Server(PRODUCTS[request.param], admin_url, database)
    users = [READER, WRITER, *POWERFUL_USERS]
    conn = found.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {', '.join(SHOP_TABLES)}")
            for statement in SHOP_MYSQL_SQL.read_text(encoding="utf-8").split(";\n"):
                if statement.strip():
                    cursor.execute(statement)
            _drop_users(cursor, users)
            for user in users:
                cursor.execute(f"CREATE USER '{user}'@'%%' IDENTIFIED BY %s", [PASSWORD])  # %% for PyMySQL
                cursor.execute(f"GRANT SELECT ON `{database}`.* TO '{user}'@'%'")
            cursor.execute(f"GRANT INSERT, CREATE TEMPORARY TABLES ON `{database}`.* TO '{WRITER}'@'%'")
            cursor.execute("GRANT FILE ON *.* TO 'pseudogate_files'@'%'")
            cursor.execute("GRANT SUPER ON *.* TO 'pseudogate_super'@'%'")
            # Granted, not made a default role: the user can turn it on, so it still counts.
            cursor.execute(f"CREATE ROLE {FILE_ROLE}")
            cursor.execute(f"GRANT FILE ON *.* TO {FILE_ROLE}")
            cursor.execute(f"GRANT {FILE_ROLE} TO 'pseudogate_role_files'@'%'")
    finally:
        conn.close()
    yield found
    conn = found.admin()
    try:
        with conn.cursor() as cursor:
            # A query the time limit failed to stop still holds the shop's tables, and DROP TABLE
            # would wait for it as long as lock_wait_timeout allows, a year by default.
            cursor.execute(
                "SELECT ID FROM information_schema.PROCESSLIST WHERE USER IN (" + ", ".join(["%s"] * len(users)) + ")",
                users,
            )
            for (connection_id,) in cursor.fetchall():
                cursor.execute(f"KILL {int(connection_id)}")
            _drop_users(cursor, users)
            cursor.execute(f"DROP TABLE IF EXISTS {', '.join(SHOP_TABLES)}")
    finally:
        conn.close()


def _drop_users(cursor, users: list[str]) -> None:
    cursor.execute("DROP USER IF EXISTS " + ", ".join(f"'{user}'@'%'" for user in users))
    cursor.execute(f"DROP ROLE IF EXISTS {FILE_ROLE}")


def mysql_gateway(url: str, *, secret: bytes = TEST_KEY.encode(), timeout: float | None = None) -> Gateway:
    """A gateway over the MySQL demo shop, built as serving it would: the user check, the demo's
    labels and descriptions, name detection and keys."""
    settings = load_settings(DEMO_CONFIG)
    backend = MySQLBackend(url, timeout=timeout or settings.query_timeout)
    try:
        backend.refuse_powerful_role()
        catalog = backend.load_catalog(settings.schemas)
        docs = read_dbt_manifest(settings.dbt_manifest) if settings.dbt_manifest else None
        labels = labels_from_config(settings.personal) + (docs.labels if docs else [])
        apply_labels(catalog.tables, labels, docs)
        detect_columns(
            catalog.tables, labels_from_config({k: "PII" for k in settings.public}, "public"), "names", settings.strict
        )
        backend.load_keys(catalog)
    except BaseException:
        backend.close()
        raise
    return Gateway(backend, catalog, TokenKey(secret), max_rows=settings.max_rows)


@pytest.fixture
def gateway(server):
    gateway = mysql_gateway(server.url(READER))
    yield gateway
    gateway.backend.close()


@pytest.fixture
def duckdb_gateway(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def test_the_mysql_shop_holds_the_same_rows_as_shop_sql(server, demo_duckdb):
    """The goal: CI loads the demo shop into MySQL as a copy of shop.sql."""
    conn = server.admin()
    try:
        with duckdb.connect(str(demo_duckdb), read_only=True) as kept:
            for table in SHOP_TABLES:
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


def test_reveal_finds_the_value_behind_a_token(server, gateway):
    """Intent: the plan's token lookup, pseudogate reveal: the database computes each value's token
    from the key's pads and returns the value whose token matches, as the text it hashed."""
    found = look_up(gateway.backend, gateway.catalog, gateway.key, expected_token("EMAIL", TOP_CUSTOMER["email"]))
    assert (found.values, found.where) == ([TOP_CUSTOMER["email"]], f"{server.database}.customers.email")


@pytest.mark.parametrize("key_bytes", [32, 100])
def test_tokens_hold_for_a_key_of_any_bytes(server, key_bytes):
    """A key from random bytes, as pseudogate draws when none is set, puts bytes over 0x7f in the pads;
    one over 64 bytes is hashed first. The token stays the HMAC of the value."""
    secret = secrets.token_bytes(key_bytes)
    gateway = mysql_gateway(server.url(READER), secret=secret)
    try:
        rows = gateway.query(f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}", "run_query").rows
    finally:
        gateway.backend.close()
    digest = hmac.new(secret, TOP_CUSTOMER["email"].encode(), hashlib.sha256).hexdigest()
    assert rows == [(f"EMAIL_{digest[:16]}",)]


def test_a_binary_column_is_hashed_from_its_stored_bytes(server):
    """Bytes that are not UTF-8 do not survive a conversion to it: MySQL makes them NULL and MariaDB
    '?', so two badges would share a token. The token is the HMAC of the stored bytes instead."""
    badges = [(1, b"\x00\xff\x10"), (2, b"\x00\xfe\x10"), (3, None)]
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE pseudogate_badges (id INTEGER PRIMARY KEY, badge VARBINARY(16))")
            cursor.executemany("INSERT INTO pseudogate_badges VALUES (%s, %s)", badges)
        gateway = mysql_gateway(server.url(READER))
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


def test_a_server_sql_mode_that_reads_sql_differently_changes_no_token(server):
    """ANSI quotes, || and no backslash escapes, or MariaDB's ORACLE mode, where CONCAT skips a NULL,
    would turn the NULL phone into a token and change what a literal holds."""
    modes = "ORACLE,NO_BACKSLASH_ESCAPES" if server.product == "MariaDB" else "ANSI,NO_BACKSLASH_ESCAPES"
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT @@GLOBAL.sql_mode")
            (before,) = cursor.fetchone()
            cursor.execute("SET GLOBAL sql_mode = %s", [modes])
        try:
            gateway = mysql_gateway(server.url(READER))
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


def test_a_write_past_the_parser_fails_in_the_server(server):
    """The goal's second read-only layer, in two parts: the session is READ ONLY, and each query runs
    in START TRANSACTION READ ONLY. Each stops a write that got past the parser on its own, even as a
    user allowed to write."""
    import pymysql

    gateway = mysql_gateway(server.url(WRITER))
    insert = "INSERT INTO orders VALUES (9999, 1, '2025-06-01', 10.00, 'shipped')"
    try:
        with pytest.raises(pymysql.MySQLError) as in_session:
            with gateway.backend._open().cursor() as cursor:
                cursor.execute(insert)  # autocommit, outside the backend's transaction
        with gateway.backend._open().cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION READ WRITE")
        with pytest.raises(DatabaseError) as in_transaction:
            gateway.backend.execute(Rewritten(sql=insert, tables=[], uses_key=False), gateway.key, 10)
        reply = gateway.run_query("SELECT count(*) FROM orders")
    finally:
        gateway.backend.close()
    assert in_session.value.args[0] == 1792  # ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION
    # MariaDB's message ends without the full stop MySQL's has.
    assert str(in_transaction.value).rstrip(".") == "Cannot execute statement in a READ ONLY transaction"
    assert table_rows(reply) == [[str(ORDER_COUNT)]]


@pytest.mark.parametrize("user", ["root", *POWERFUL_USERS])
def test_a_user_that_can_reach_server_files_or_settings_is_refused(server, user):
    """The goal: refuse to serve as root or a user holding SUPER or FILE, as Postgres refuses a superuser."""
    url = server.admin_url if user == "root" else server.url(user)
    why = "it is root" if user == "root" else POWERFUL_USERS[user]
    with pytest.raises(RuntimeError) as refused:
        mysql_gateway(url)
    assert str(refused.value) == (
        f"refusing to connect to {server.product} as {user}: {why}, so it can read or write files on the "
        "database server or change its settings. Connect as a user that can only SELECT the tables you serve."
    )


def test_a_query_past_the_time_limit_is_stopped_and_the_next_one_answers(server):
    """The goal: the query time limit maps to max_execution_time (MySQL) or max_statement_time (MariaDB)."""
    gateway = mysql_gateway(server.url(READER), timeout=1)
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


def test_a_time_limit_under_a_microsecond_still_stops_a_query(server, gateway):
    """MariaDB keeps max_statement_time in whole microseconds and reads 0 as no limit, so a limit
    under a microsecond would have let the query run with none."""
    backend = MySQLBackend(server.url(READER), timeout=1e-7)
    query = rewrite(JOIN_OF_FIVE, gateway.catalog, max_rows=10)
    stopped = in_background(backend.execute, query, TokenKey(TEST_KEY.encode()), 10).exception(timeout=3)
    backend.close()
    assert isinstance(stopped, QueryTimeout)


def test_schema_lists_the_shop_from_information_schema(server, gateway):
    """The goal: catalog columns from information_schema, with the tables' comments and keys."""
    lines = gateway.schema().splitlines()
    db = server.database
    assert [line.split("(")[0] for line in lines] == [f"{db}.{table}" for table in sorted(SHOP_TABLES)]
    assert lines[0].startswith(
        f'{db}.customers(id int pk "Customer number, used by orders.customer_id.", '
        'full_name varchar token:PERSON "First and last name.", '
        'email varchar token:EMAIL "Email address the customer signed up with.", '
        'phone varchar token:PHONE "Phone number.", birth_date date token:DATE "Date of birth.", '
        'city varchar "City from the shipping address, as the shopper typed it.", '
        'signed_up_on date "Day the shopper created an account.")'
    )
    assert 'total decimal "Order total in dollars."' in lines[2]


def test_a_misspelled_column_is_answered_with_the_tables_columns(server, gateway):
    """MySQL's unknown-column error gets the answer every backend gives: the table and its columns."""
    with pytest.raises(GatewayError) as answer:
        gateway.run_query("SELECT c.emial FROM customers c")
    assert str(answer.value) == (
        f"The database rejected the query. Column emial is not in {server.database}.customers. "
        "Its columns: id, full_name, email, phone, birth_date, city, signed_up_on. The closest matches: email."
    )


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
    "sql",
    [
        "SELECT CAST(email AS UNSIGNED) - 1 FROM customers",
        "SELECT (email + 1e308) * 10 FROM customers",
        # The server cuts its message at 511 characters. 350 characters in front of the token's
        # expression put the cut inside the first pad, where TokenKey.appears_in cannot see it.
        f"SELECT CAST(CONCAT('{'a' * 350}', email) AS UNSIGNED) - 1 FROM customers",
    ],
)
def test_an_error_that_quotes_the_token_sql_never_shows_a_pad(server, gateway, sql):
    """An out-of-range error, BIGINT UNSIGNED or DOUBLE, quotes the expression that failed, and over a
    token column that expression holds the pads in hex. The key must never reach a reply."""
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query(sql)
    assert str(rejected.value) == (
        f"The database rejected the query: {server.product} error 1690 (details withheld because they quote "
        "the SQL that computes tokens). Token columns hold text, so a cast or arithmetic on one is a likely cause."
    )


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
