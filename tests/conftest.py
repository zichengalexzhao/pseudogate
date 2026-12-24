"""Shared fixtures: the demo shop on DuckDB and, when configured, on Postgres.

Postgres tests run when PSEUDOGATE_TEST_POSTGRES_DSN names a throwaway database and a
superuser of its server; the fixture drops and recreates the demo tables in its default
schema (and the demo clinic in a schema named clinic, for PHI mode), sets the database's DateStyle to a non-ISO one, adds the dblink extension when
the server has it, and creates the roles below, which it drops when the tests end. The
gateway refuses a superuser, so it connects as pseudogate_reader, which can only SELECT
the demo tables, as a deployment would. With the pg_stat_statements extension installed there in a schema other than the default one,
a test also reads query history; in the default schema the suggest tests would sample it.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import duckdb
import pytest

from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_SQL, DEMO_CONFIG, SHOP_SQL, build_demo_duckdb

# Set before any test imports spaCy: BLIS reads them once, and its threaded matrix multiply
# crashed Python on macOS (see freetext._single_thread_blas).
os.environ.setdefault("BLIS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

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


def wait_until_running(backend, timeout: float = 10.0) -> None:
    """Wait until a query holds the backend's connection, so the next one is sent while it runs."""
    deadline = time.monotonic() + timeout
    while not backend._lock.locked():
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
    """Tests start as on a plain install; a test that wants Presidio patches its own detector in.

    Loading the spaCy model takes seconds and would turn on value checks, which run in the background.
    """

    def missing():
        raise RuntimeError("presidio is not installed")

    monkeypatch.setattr("pseudogate.cli.Detector", missing)


@pytest.fixture(autouse=True)
def detected_file(tmp_path):
    DETECTED_FILE[:] = [tmp_path / "pseudogate.detected.yaml"]
    return DETECTED_FILE[0]
