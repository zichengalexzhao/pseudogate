"""Shared fixtures: the demo shop on DuckDB and, when configured, on Postgres.

Postgres tests run when PSEUDOGATE_TEST_POSTGRES_DSN names a throwaway database and a
superuser of its server; the fixture drops and recreates the demo tables in its default
schema (and the demo clinic in a schema named clinic, for PHI mode), sets the database's DateStyle to a non-ISO one, adds the dblink extension when
the server has it, and creates the roles below, which it drops when the tests end. The
gateway refuses a superuser, so it connects as pseudogate_reader, which can only SELECT
the demo tables, as a deployment would. With the pg_stat_statements extension installed there in a schema other than the default one,
a test also reads query history; in the default schema the suggest tests would sample it.

MySQL and MariaDB tests run when PSEUDOGATE_TEST_MYSQL_URL or PSEUDOGATE_TEST_MARIADB_URL names a
throwaway database as root of its server, as mysql://root:password@host:3306/database. The
fixtures drop and recreate the demo shop's tables in that database from
src/pseudogate/demo/shop.mysql.sql, drop and recreate a database of the same name with _clinic
added holding the demo clinic from src/pseudogate/demo/clinic.mysql.sql, and create the users
below; when the tests end they drop that database and the users, ending their connections. The
reader can only SELECT the demo tables, as a deployment would; the writer can also write them;
the other users hold FILE, SUPER, or FILE through a role, which the backend must refuse.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest

from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_MYSQL_SQL, CLINIC_SQL, DEMO_CONFIG, SHOP_MYSQL_SQL, SHOP_SQL, build_demo_duckdb

TEST_KEY = "pseudogate-test-key-0123456789"
POSTGRES_DSN = os.environ.get("PSEUDOGATE_TEST_POSTGRES_DSN")  # a superuser, for setting up and watching
READER_ROLE = "pseudogate_reader"
# Made for each run: the roles can sign in, and the program runner can run programs on the server.
READER_PASSWORD = secrets.token_urlsafe(24)
# Can run programs on the server through COPY ... TO PROGRAM, without being a superuser.
PROGRAM_ROLE = "pseudogate_program_runner"

# Customer 7 of the demo shop, typed from src/pseudogate/demo/shop.sql. With 12 orders,
# the most of any customer, it answers "Which customers ordered most?".
TOP_CUSTOMER = {
    "id": 7,
    "full_name": "Kenji Bauer",
    "email": "kenji.bauer@example.com",
    "phone": "+1-202-555-0106",
    "birth_date": "1983-08-11",
    "city": "Milltown",
    "orders": 12,
}
CUSTOMER_COUNT = 40
ORDER_COUNT = 146
SIGNUPS_FROM_CUSTOMERS = 18  # newsletter_signups rows whose email belongs to a customer
# From the runaway-query probe behind query_timeout: it passes every check, and on the demo
# shop's 146 orders it would run for hours.
JOIN_OF_FIVE = "SELECT sum(a.total+b.total+c.total+d.total+e.total) FROM orders a, orders b, orders c, orders d, orders e"


def stopped_after(seconds) -> str:
    """What the agent is told when a query runs past query_timeout, typed from the plan."""
    return f"The query ran longer than {seconds} s and was stopped. Add filters, aggregate first or use a smaller LIMIT."


def in_background(call, *args) -> Future:
    """Run a call in a daemon thread: a query that is never stopped fails its test's wait
    instead of holding the test run open at exit."""
    done: Future = Future()

    def run():
        try:
            done.set_result(call(*args))
        except BaseException as error:
            done.set_exception(error)

    threading.Thread(target=run, daemon=True).start()
    return done


def wait_until_running(backend, timeout: float = 10.0, lock: str = "_lock") -> None:
    """Wait until a query holds the backend's connection, so the next one is sent while it runs.
    ``lock`` names the lock of the connection to watch: _hint_lock for schema hint queries."""
    deadline = time.monotonic() + timeout
    while not getattr(backend, lock).locked():
        if time.monotonic() > deadline:
            raise AssertionError("no query took the connection")
        time.sleep(0.01)


# schema's value hints for orders, typed from src/pseudogate/demo/shop.sql
STATUS_VALUES = "values:delivered|returned|shipped"
ORDER_DATES = "range:2023-02-09..2025-11-07"


def expected_token(kind: str, value: str, key: str = TEST_KEY) -> str:
    """The token worked out with Python's own HMAC, independent of the SQL under test."""
    digest = hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()
    return f"{kind}_{digest[:16]}"


@pytest.fixture(scope="session")
def demo_duckdb(tmp_path_factory) -> Path:
    return build_demo_duckdb(tmp_path_factory.mktemp("demo") / "shop.duckdb")


@pytest.fixture
def export_shop(demo_duckdb):
    def export(table: str, path: Path, options: str = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        literal = str(path).replace("'", "''")
        with duckdb.connect(str(demo_duckdb), read_only=True) as con:
            con.execute(f"COPY {table} TO '{literal}' {options}")
        return path

    return export


@pytest.fixture(scope="session")
def raw_personal_values(demo_duckdb) -> list[str]:
    """Every raw personal value in the demo shop, read straight from the database."""
    with duckdb.connect(str(demo_duckdb), read_only=True) as con:
        rows = con.execute(
            "SELECT full_name, email, phone, CAST(birth_date AS VARCHAR) FROM customers "
            "UNION ALL SELECT email, NULL, NULL, NULL FROM newsletter_signups"
        ).fetchall()
    return sorted({value for row in rows for value in row if value})


@pytest.fixture(scope="session")
def postgres_demo():
    if not POSTGRES_DSN:
        pytest.skip("set PSEUDOGATE_TEST_POSTGRES_DSN to run the Postgres tests")
    import psycopg

    from psycopg import sql

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        # A server whose dates print as 11/08/1983 must still give ISO-date tokens.
        database = conn.execute("SELECT current_database()").fetchone()[0]
        conn.execute(sql.SQL("ALTER DATABASE {} SET DateStyle = 'SQL, DMY'").format(sql.Identifier(database)))
        conn.execute("DROP TABLE IF EXISTS customers, orders, newsletter_signups, support_notes")
        conn.execute(SHOP_SQL.read_text(encoding="utf-8"))
        # Statistics put raw sample values in pg_stats, a view the bypass tests must not reach.
        conn.execute("ANALYZE customers, orders, newsletter_signups, support_notes")
        if conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'dblink'").fetchone():
            conn.execute("CREATE EXTENSION IF NOT EXISTS dblink")
        schema = conn.execute("SELECT current_schema()").fetchone()[0]
        for role in (READER_ROLE, PROGRAM_ROLE):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role]).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            conn.execute(sql.SQL("ALTER ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(sql.Identifier(role), READER_PASSWORD))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role)))
            conn.execute(
                sql.SQL("GRANT SELECT ON customers, orders, newsletter_signups, support_notes TO {}").format(sql.Identifier(role))
            )
        conn.execute(sql.SQL("GRANT pg_execute_server_program TO {}").format(sql.Identifier(PROGRAM_ROLE)))
    yield role_dsn(READER_ROLE)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        for role in (READER_ROLE, PROGRAM_ROLE):
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


CLINIC_SCHEMA = "clinic"


@pytest.fixture(scope="session")
def clinic_duckdb(tmp_path_factory) -> Path:
    return build_demo_duckdb(tmp_path_factory.mktemp("clinic") / "clinic.duckdb", "clinic")


@pytest.fixture(params=["duckdb", "postgres"])
def clinic_source(request, clinic_duckdb):
    if request.param == "duckdb":
        return "duckdb", str(clinic_duckdb)
    return "postgres", request.getfixturevalue("postgres_clinic")


@pytest.fixture(scope="session")
def postgres_clinic(postgres_demo):
    """The demo clinic in its own schema of the test database, readable by the reader role."""
    import psycopg

    from psycopg import sql

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        schema = sql.Identifier(CLINIC_SCHEMA)
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        conn.execute(sql.SQL("SET search_path TO {}").format(schema))
        conn.execute(CLINIC_SQL.read_text(encoding="utf-8"))
        reader = sql.Identifier(READER_ROLE)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, reader))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, reader))
    yield postgres_demo
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(CLINIC_SCHEMA)))


MYSQL_ADMIN_URLS = {
    "mysql": os.environ.get("PSEUDOGATE_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("PSEUDOGATE_TEST_MARIADB_URL"),
}
MYSQL_PRODUCTS = {"mysql": "MySQL", "mariadb": "MariaDB"}
MYSQL_SHOP_TABLES = ("customers", "orders", "support_notes", "newsletter_signups")
MYSQL_READER = "pseudogate_reader"
# Can write the demo tables, as a careless deployment's user could; the read-only layers must stop it.
MYSQL_WRITER = "pseudogate_writer"
MYSQL_FILE_ROLE = "pseudogate_file_role"
# The users the backend must refuse, each with the reason its refusal gives.
MYSQL_POWERFUL_USERS = {
    "pseudogate_files": "it holds the FILE privilege",
    "pseudogate_super": "it holds the SUPER privilege",
    "pseudogate_role_files": f"it holds the FILE privilege through the role {MYSQL_FILE_ROLE}",
}
MYSQL_PASSWORD = secrets.token_urlsafe(24)  # made for each run, for the users the fixtures create
_MYSQL_USERS = [MYSQL_READER, MYSQL_WRITER, *MYSQL_POWERFUL_USERS]


@dataclass
class MySQLServer:
    product: str  # MySQL or MariaDB, as the backend names it
    admin_url: str
    database: str

    def url(self, user: str, database: str | None = None) -> str:
        from pseudogate.backends import mysql_connect_args

        args = mysql_connect_args(self.admin_url)
        return f"mysql://{user}:{MYSQL_PASSWORD}@{args['host']}:{args['port']}/{database or self.database}"

    def admin(self):
        import pymysql

        from pseudogate.backends import mysql_connect_args

        return pymysql.connect(**mysql_connect_args(self.admin_url), autocommit=True)


def _mysql_shop(product: str):
    admin_url = MYSQL_ADMIN_URLS[product]
    if not admin_url:
        variable = "PSEUDOGATE_TEST_MYSQL_URL" if product == "mysql" else "PSEUDOGATE_TEST_MARIADB_URL"
        pytest.skip(f"set {variable} to run the {MYSQL_PRODUCTS[product]} tests")
    pytest.importorskip("pymysql")
    from pseudogate.backends import mysql_connect_args

    database = mysql_connect_args(admin_url)["database"]
    found = MySQLServer(MYSQL_PRODUCTS[product], admin_url, database)
    conn = found.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {', '.join(MYSQL_SHOP_TABLES)}")
            _run_mysql_file(cursor, SHOP_MYSQL_SQL)
            _drop_mysql_users(cursor)
            for user in _MYSQL_USERS:
                cursor.execute(f"CREATE USER '{user}'@'%%' IDENTIFIED BY %s", [MYSQL_PASSWORD])  # %% for PyMySQL
                cursor.execute(f"GRANT SELECT ON `{database}`.* TO '{user}'@'%'")
            cursor.execute(f"GRANT INSERT, CREATE TEMPORARY TABLES ON `{database}`.* TO '{MYSQL_WRITER}'@'%'")
            cursor.execute("GRANT FILE ON *.* TO 'pseudogate_files'@'%'")
            cursor.execute("GRANT SUPER ON *.* TO 'pseudogate_super'@'%'")
            # Granted, not made a default role: the user can turn it on, so it still counts.
            cursor.execute(f"CREATE ROLE {MYSQL_FILE_ROLE}")
            cursor.execute(f"GRANT FILE ON *.* TO {MYSQL_FILE_ROLE}")
            cursor.execute(f"GRANT {MYSQL_FILE_ROLE} TO 'pseudogate_role_files'@'%'")
    finally:
        conn.close()
    yield found
    conn = found.admin()
    try:
        with conn.cursor() as cursor:
            _end_mysql_connections(cursor)
            _drop_mysql_users(cursor)
            cursor.execute(f"DROP TABLE IF EXISTS {', '.join(MYSQL_SHOP_TABLES)}")
    finally:
        conn.close()


def _mysql_clinic(server: MySQLServer):
    """The demo clinic in a database of its own, readable by the reader; yields the reader's URL for it."""
    database = f"{server.database}_clinic"
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
            cursor.execute(f"CREATE DATABASE `{database}` DEFAULT CHARACTER SET utf8mb4")
            cursor.execute(f"USE `{database}`")
            _run_mysql_file(cursor, CLINIC_MYSQL_SQL)
            cursor.execute(f"GRANT SELECT ON `{database}`.* TO '{MYSQL_READER}'@'%'")
    finally:
        conn.close()
    yield server.url(MYSQL_READER, database)
    conn = server.admin()
    try:
        with conn.cursor() as cursor:
            _end_mysql_connections(cursor)
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
    finally:
        conn.close()


def _run_mysql_file(cursor, path: Path) -> None:
    for statement in path.read_text(encoding="utf-8").split(";\n"):
        if statement.strip():
            cursor.execute(statement)


def _end_mysql_connections(cursor) -> None:
    # A query the time limit failed to stop still holds the demo tables, and DROP TABLE or DROP
    # DATABASE would wait for it as long as lock_wait_timeout allows, a year by default.
    cursor.execute(
        "SELECT ID FROM information_schema.PROCESSLIST WHERE USER IN (" + ", ".join(["%s"] * len(_MYSQL_USERS)) + ")",
        _MYSQL_USERS,
    )
    for (connection_id,) in cursor.fetchall():
        cursor.execute(f"KILL {int(connection_id)}")


def _drop_mysql_users(cursor) -> None:
    cursor.execute("DROP USER IF EXISTS " + ", ".join(f"'{user}'@'%'" for user in _MYSQL_USERS))
    cursor.execute(f"DROP ROLE IF EXISTS {MYSQL_FILE_ROLE}")


@pytest.fixture(scope="session")
def mysql_shop():
    yield from _mysql_shop("mysql")


@pytest.fixture(scope="session")
def mariadb_shop():
    yield from _mysql_shop("mariadb")


@pytest.fixture(scope="session", params=["mysql", "mariadb"])
def mysql_server(request) -> MySQLServer:
    """The demo shop on MySQL, then on MariaDB."""
    return request.getfixturevalue(f"{request.param}_shop")


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def shop_source(request, demo_duckdb):
    """The demo shop on each database the tests can start, as (option, source) for open_gateway.

    MySQL and MariaDB serve shop.mysql.sql through --mysql, signed in as the reader user.
    """
    if request.param == "duckdb":
        return "duckdb", str(demo_duckdb)
    if request.param == "postgres":
        return "postgres", request.getfixturevalue("postgres_demo")
    return "mysql", request.getfixturevalue(f"{request.param}_shop").url(MYSQL_READER)


@pytest.fixture(scope="session")
def mysql_clinic(mysql_shop):
    yield from _mysql_clinic(mysql_shop)


@pytest.fixture(scope="session")
def mariadb_clinic(mariadb_shop):
    yield from _mysql_clinic(mariadb_shop)


def role_dsn(role: str) -> str:
    """The test database's connection string, signed in as one of the roles the fixture made."""
    from psycopg.conninfo import make_conninfo

    return make_conninfo(POSTGRES_DSN, user=role, password=READER_PASSWORD)


DETECTED_FILE: list[Path] = []  # this test's saved-detections file, set by an autouse fixture


def open_gateway(backend: str, source: str, *extra: str, monkeypatch, key: str = TEST_KEY):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", key)
    args = [f"--{backend}", source, "--config", str(DEMO_CONFIG), "--detected-file", str(DETECTED_FILE[0]), *extra]
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()  # the value scan runs in the background; most tests want it finished
    if gateway.hints:
        gateway.hints.join()  # and so do schema's value hints
    return gateway


@pytest.fixture(params=["duckdb", "postgres"])
def backend_source(request, demo_duckdb):
    if request.param == "duckdb":
        return "duckdb", str(demo_duckdb)
    return "postgres", request.getfixturevalue("postgres_demo")


@pytest.fixture
def gateway(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def leaked_values(values: list[str], text: str) -> list[str]:
    """The values that show up in text as they are, as hex in either case or as base64.

    A raw value can come back encoded: as a bytes cell (0x and lowercase hex), from HEX() or
    encode(..., 'hex'), or from TO_BASE64(), and a plain match misses each of those.
    """
    def forms(value: str) -> tuple[str, ...]:
        raw = value.encode()
        return value, raw.hex(), raw.hex().upper(), base64.b64encode(raw).decode()

    return [value for value in values if any(form in text for form in forms(value))]


def watch_database(gateway, monkeypatch) -> list[str]:
    """The SQL of every query the gateway sends to the database from now on."""
    sent = []
    execute = gateway.backend.execute

    def watched(query, *rest):
        sent.append(query.sql)
        return execute(query, *rest)

    monkeypatch.setattr(gateway.backend, "execute", watched)
    return sent


def table_rows(text: str) -> list[list[str]]:
    """The body rows of the markdown table a tool returned, as cell strings."""
    lines = [line for line in text.splitlines() if line.startswith("| ")]
    return [[cell.strip() for cell in line.strip()[2:-2].split(" | ")] for line in lines[2:]]


@pytest.fixture(scope="session")
def detector():
    """One real Presidio detector for the session: loading the spaCy model takes seconds."""
    from pseudogate.freetext import Detector

    return Detector()


@pytest.fixture(autouse=True)
def plain_install(monkeypatch):
    """Tests start as on a plain install, where value checks find text by fixed patterns; a test
    that wants Presidio patches its own detector in, as loading the spaCy model takes seconds.
    """

    def missing():
        raise RuntimeError("presidio is not installed")

    monkeypatch.setattr("pseudogate.cli.Detector", missing)


@pytest.fixture
def presidio_missing(monkeypatch):
    """presidio and spaCy cannot be imported, as on a plain install. They are installed here for
    the tests that need them, so without this a plain-install path that imports them still passes."""
    blocked = ("presidio_analyzer", "presidio_anonymizer", "spacy")
    # A submodule an earlier test imported stays in sys.modules, and `from spacy.lang.en.stop_words
    # import STOP_WORDS` takes it from there without looking at spacy, so it is blocked too.
    for name in [*blocked, *(key for key in sys.modules if key.split(".")[0] in blocked)]:
        monkeypatch.setitem(sys.modules, name, None)
    # Imported again under the lines above, as a person's server would import it.
    monkeypatch.delitem(sys.modules, "pseudogate.chatnames", raising=False)


@pytest.fixture(autouse=True)
def detected_file(tmp_path):
    DETECTED_FILE[:] = [tmp_path / "pseudogate.detected.yaml"]
    return DETECTED_FILE[0]
