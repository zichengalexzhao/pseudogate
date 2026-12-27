"""The Postgres endpoint, `pseudogate serve-pg`, driven by real Postgres clients.

Intent: the project's plan asks for `pseudogate serve-pg`, so an agent can be given
pseudogate's address instead of the database's and any Postgres client gets tokens. Its
checks: psql and psycopg against the demo return tokens; writes are refused; a wrong
password is refused; it does not listen beyond localhost unless configured; every query
goes through the same rewrite, refusals and audit log; catalog queries show only the
served tables. The bypass set runs through the endpoint in test_bypass.py. From a reported
leak: a column found by its values to hold personal data inside text gives a Postgres client
no raw value either. From the plan's runaway-query probe: a query stopped at query_timeout
reaches a Postgres client as SQLSTATE 57014, what Postgres sends for a statement timeout,
and the session goes on.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import hashlib
import hmac
import json
import logging
import os
import secrets
import select
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import duckdb
import psycopg
import pytest
from conftest import (
    CLINIC_SCHEMA,
    CUSTOMER_COUNT,
    JOIN_OF_FIVE,
    MYSQL_READER,
    ORDER_COUNT,
    POSTGRES_DSN,
    TOP_CUSTOMER,
    expected_token,
    in_background,
    open_gateway,
    stopped_after,
    table_rows,
    watch_database,
)
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from test_catalog_reload import GRANT, as_owner, open_phi_clinic
from test_free_text import KENJI_NOTE, RAW_TEXT_QUERIES
from test_phi import open_clinic
from test_phi_text import Marks

from bench.phi.traces import packb, packed_message
from pseudogate import phi, pgwire
from pseudogate.backends import PostgresBackend
from pseudogate.cli import build_endpoint, endpoint_password, main, parse_serve_pg_args
from pseudogate.gateway import GatewayError
from pseudogate.pgtypes import SCALARS
from pseudogate.pgwire import PASSWORD_ENV, PgServer, open_tls
from pseudogate.rewrite import rewrite
from pseudogate.source import SOURCE_ENV, SOURCE_OPTIONS

SERVED = ["customers", "newsletter_signups", "orders", "support_notes"]
KENJI = expected_token("PERSON", TOP_CUSTOMER["full_name"])
KENJI_EMAIL = expected_token("EMAIL", TOP_CUSTOMER["email"])


@dataclass
class Endpoint:
    server: PgServer
    password: str

    def conninfo(self, **options) -> str:
        values = dict(
            host=self.server.host, port=self.server.port, user="agent", dbname="shop",
            password=self.password, application_name="endpoint-test", connect_timeout=5,
        )
        values.update(options)
        return make_conninfo(**{k: v for k, v in values.items() if v is not None})

    def connect(self, autocommit: bool = True, **options) -> psycopg.Connection:
        return psycopg.connect(self.conninfo(**options), autocommit=autocommit)


def serve(gateway, **options) -> Endpoint:
    password = secrets.token_urlsafe(24)
    server = PgServer(gateway, password=password, port=0, **options)
    server.start()
    return Endpoint(server, password)


@pytest.fixture
def audit_path(tmp_path) -> Path:
    return tmp_path / "audit.jsonl"


@pytest.fixture
def gateway(backend_source, monkeypatch, audit_path):
    gateway = open_gateway(*backend_source, "--audit-log", str(audit_path), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()
    gateway.audit.close()


@pytest.fixture
def endpoint(gateway):
    served = serve(gateway)
    yield served
    served.server.close()


@pytest.fixture
def sent_to_database(gateway, monkeypatch) -> list[str]:
    return watch_database(gateway, monkeypatch)


# ---- tokens ------------------------------------------------------------------------------


def test_psycopg_reads_tokens_equal_to_pythons_own_hmac(endpoint):
    with endpoint.connect() as conn:
        rows = conn.execute("SELECT id, full_name, email, city FROM customers WHERE id = 7").fetchall()
    assert rows == [(7, KENJI, KENJI_EMAIL, TOP_CUSTOMER["city"])]


def test_bound_parameters_and_binary_results_give_the_same_tokens(endpoint, gateway):
    agent = table_rows(gateway.run_query("SELECT full_name, email FROM customers WHERE id = 7"))
    with endpoint.connect() as conn:
        with conn.cursor(binary=True) as cursor:
            cursor.execute("SELECT full_name, email, signed_up_on FROM customers WHERE id = %s", [TOP_CUSTOMER["id"]])
            rows = cursor.fetchall()
    assert [list(row[:2]) for row in rows] == agent == [[KENJI, KENJI_EMAIL]]
    assert rows[0][2] == datetime.date(2023, 10, 11)  # signed_up_on of customer 7 in shop.sql


def test_the_top_customer_question_works_through_the_endpoint(endpoint):
    with endpoint.connect() as conn:
        top = conn.execute(
            "SELECT c.email, count(*) FROM customers c JOIN orders o ON o.customer_id = c.id "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
        ).fetchall()
    assert top == [(KENJI_EMAIL, TOP_CUSTOMER["orders"])]


needs_psql = pytest.mark.skipif(shutil.which("psql") is None, reason="psql is not installed")


def psql(endpoint: Endpoint, command: str) -> str:
    """psql's unaligned output, without headers, of one command sent through the endpoint."""
    done = subprocess.run(
        ["psql", "-X", "-A", "-t", "-h", endpoint.server.host, "-p", str(endpoint.server.port),
         "-U", "agent", "-d", "shop", "-c", command],
        env=dict(os.environ, PGPASSWORD=endpoint.password, PGCONNECT_TIMEOUT="5"),
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@needs_psql
def test_psql_reads_tokens_and_lists_the_served_tables(shop_source, monkeypatch):
    """Also over MySQL and MariaDB, from the plan's MySQL proof part, which asks to try serve-pg
    with psql there. Their results come back as PyMySQL reads them, so an integer column comes
    back, and is listed, as bigint."""
    integer = "bigint" if shop_source[0] == "mysql" else "integer"
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    endpoint = serve(gateway)
    try:
        assert psql(endpoint, "SELECT full_name, email FROM customers WHERE id = 7").split() == [f"{KENJI}|{KENJI_EMAIL}"]
        assert [line.split("|")[1] for line in psql(endpoint, r"\dt").split()] == SERVED
        described = [line.split("|")[:2] for line in psql(endpoint, r"\d customers").split()]
        assert described[:3] == [["id", integer], ["full_name", "text"], ["email", "text"]]
        described = [line.split("|")[:2] for line in psql(endpoint, r"\d orders").split()]
        assert described[2:4] == [["ordered_on", "date"], ["total", "numeric"]]
    finally:
        endpoint.server.close()
        gateway.backend.close()


# ---- bound parameters --------------------------------------------------------------------

ROUND_TRIP = [
    "O'Brien",
    "back\\slash and \\x00",
    "line one\nline two",
    "ünïcødé ✓",
    "$1 $2",
    "'; DROP TABLE orders; --",
    "",
    7,
    -5,
    2**40,
    3.5,
    decimal.Decimal("12.345"),
    True,
    None,
    datetime.date(2024, 2, 29),
    datetime.datetime(2024, 1, 2, 3, 4, 5, 678000),
    b"\x00\xffbytes",
    [1, 2, 3],
]
# psycopg sends a list of strings with no type, so Postgres itself returns it as array text.
UNTYPED_LIST = (["a", "b,c", 'd"e'], '{a,"b,c","d\\"e"}')


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
@pytest.mark.parametrize("value", [(v, v) for v in ROUND_TRIP] + [UNTYPED_LIST], ids=lambda pair: repr(pair[0]))
def test_a_bound_parameter_comes_back_as_postgres_returns_it(endpoint, value, binary):
    sent, returned = value
    with endpoint.connect() as conn:
        (got,) = conn.execute("SELECT %s AS v", [sent], binary=binary).fetchone()
    # The type too: 3.5 == Decimal("3.5") in Python, but a float sent must not come back as numeric.
    assert (type(got), got) == (type(returned), returned)


def test_parameters_reach_the_database_as_literals_checked_like_typed_sql(endpoint, gateway, sent_to_database):
    with endpoint.connect() as conn:
        rows = conn.execute("SELECT city FROM customers WHERE id = %s AND city <> %s", [7, "x' OR '1'='1"]).fetchall()
    typed = "SELECT city FROM customers WHERE id = 7 AND city <> 'x'' OR ''1''=''1'"
    assert rows == [(TOP_CUSTOMER["city"],)]
    assert sent_to_database == [rewrite(typed, gateway.catalog, max_rows=gateway.max_rows).sql]


def test_a_parameter_compared_with_a_token_column_is_refused_as_typed_sql(endpoint):
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.DatatypeMismatch, match="comes back as a token"):
        conn.execute("SELECT id FROM customers WHERE email = %s", [TOP_CUSTOMER["email"]])


def test_a_date_comparison_on_a_token_column_keeps_the_databases_error_code(endpoint, backend_source):
    # Intent: serve-pg passes on the error code the database gave, since clients tell errors
    # apart by it, and the gateway answers a type error on a token column with its own message
    # instead of the database's. A date function is refused before the database; an = against a
    # date reaches it, and Postgres gives 42883 for text = date.
    if backend_source[0] != "postgres":
        pytest.skip("DuckDB errors carry no SQLSTATE")
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.UndefinedFunction, match="birth_date comes back as a token"):
        conn.execute("SELECT id FROM customers WHERE birth_date = current_date")


@pytest.fixture
def shop_endpoint(shop_source, monkeypatch, audit_path):
    """serve-pg over the demo shop on each database the tests can start."""
    gateway = open_gateway(*shop_source, "--audit-log", str(audit_path), monkeypatch=monkeypatch)
    served = serve(gateway)
    yield served
    served.server.close()
    gateway.backend.close()
    gateway.audit.close()


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_a_bound_parameter_is_read_as_a_value_on_every_database(shop_endpoint, binary):
    """From trying serve-pg over MySQL and MariaDB: sqlglot's MySQL dialect reads $1 as a column
    name, so psycopg's count of customer 7's orders was refused there as a column not in orders."""
    bound = (
        "SELECT count(*), min(ordered_on) FROM orders "
        "WHERE customer_id = %s AND ordered_on >= %s AND total > %s AND status <> %s LIMIT %s"
    )
    typed = (
        "SELECT count(*), min(ordered_on) FROM orders "
        "WHERE customer_id = 7 AND ordered_on >= '2024-03-01' AND total > 50.5 AND status <> 'x'' OR ''1''=''1' LIMIT 5"
    )
    values = [TOP_CUSTOMER["id"], datetime.date(2024, 3, 1), decimal.Decimal("50.5"), "x' OR '1'='1", 5]
    with shop_endpoint.connect() as conn:
        count = conn.execute("SELECT count(*) FROM orders WHERE customer_id = %s", [TOP_CUSTOMER["id"]], binary=binary)
        assert count.fetchone() == (TOP_CUSTOMER["orders"],)
        expected = conn.execute(typed).fetchone()
        assert conn.execute(bound, values, binary=binary).fetchone() == expected
    assert expected == (6, datetime.date(2024, 3, 13))  # customer 7's orders from March 2024 over $50.50, in shop.sql


@pytest.mark.parametrize("table", ["orders", "customers"])
def test_a_column_is_typed_alike_with_rows_without_rows_and_in_the_catalog(shop_endpoint, shop_source, table):
    """From trying serve-pg over MySQL and MariaDB: a result with no rows, and so every Describe of
    a statement, announced each column as text there, as the backend read no result types."""
    sql = f"SELECT * FROM {table} WHERE {'customer_id' if table == 'orders' else 'id'} = %s"
    with shop_endpoint.connect() as conn:
        with_rows = conn.execute(sql, [TOP_CUSTOMER["id"]]).description
        without_rows = conn.execute(sql, [-1]).description
        listed = listed_columns(conn, table)
    described = described_types(shop_endpoint, sql.replace("%s", "$1"))

    def named(fields) -> list[tuple[str, str]]:
        return [(name, SCALARS[oid].sql) for name, oid in fields]

    assert named((d.name, d.type_code) for d in with_rows) == named((d.name, d.type_code) for d in without_rows)
    assert named((d.name, d.type_code) for d in without_rows) == named(described) == listed
    # MySQL and MariaDB results come back as PyMySQL reads them, with every integer a bigint.
    # Token columns are text everywhere; Postgres keeps the shop's other VARCHAR columns.
    integer = "bigint" if shop_source[0] == "mysql" else "integer"
    varchar = "character varying" if shop_source[0] == "postgres" else "text"
    types = {
        "orders": [integer, integer, "date", "numeric", varchar],
        "customers": [integer, "text", "text", "text", "text", varchar, "date"],
    }
    assert [sql_type for _, sql_type in listed] == types[table]


@pytest.mark.parametrize("binary", [False, True], ids=["simple", "extended"])
def test_a_mysql_user_variable_is_refused_as_run_query_refuses_it(mysql_server, monkeypatch, audit_path, binary):
    """From trying serve-pg over MySQL and MariaDB: SELECT @n was refused there as a named
    parameter, a reason that misleads the reader, while run_query names the user variable."""
    gateway = open_gateway("mysql", mysql_server.url(MYSQL_READER), "--audit-log", str(audit_path), monkeypatch=monkeypatch)
    served = serve(gateway)
    try:
        with pytest.raises(GatewayError) as agent:
            gateway.run_query("SELECT @n")
        with served.connect() as conn, pytest.raises(psycopg.errors.FeatureNotSupported) as client:
            conn.execute("SELECT @n", binary=binary)  # binary results go through Parse, Bind and Execute
    finally:
        served.server.close()
        gateway.backend.close()
        gateway.audit.close()
    assert client.value.diag.message_primary == str(agent.value) == (
        "User variables such as @n are not available through pseudogate; write values into the SQL instead."
    )
    lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert [(line["tool"], line["reason"]) for line in lines] == [("run_query", "variable"), ("postgres", "variable")]


# What a parameter sent to MySQL or MariaDB comes back as: as sent, or as the type MySQL keeps it as.
MYSQL_ROUND_TRIP = [(value, value) for value in ROUND_TRIP if not isinstance(value, (bool, list))] + [
    (True, 1),  # MySQL has no boolean type; TRUE is 1
    UNTYPED_LIST,
    # No zoned type either: the time is written as UTC, the time zone the endpoint reports.
    (datetime.datetime(2024, 1, 2, 3, 4, 5, 678000, tzinfo=datetime.timezone(datetime.timedelta(hours=2))),
     datetime.datetime(2024, 1, 2, 1, 4, 5, 678000)),
    (datetime.time(3, 4, 5, 500000), datetime.timedelta(hours=3, minutes=4, seconds=5, microseconds=500000)),
    (uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"), "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"),
    (Jsonb({"a": 1}), '{"a": 1}'),
]


@pytest.fixture
def mysql_endpoint(mysql_server, monkeypatch):
    gateway = open_gateway("mysql", mysql_server.url(MYSQL_READER), monkeypatch=monkeypatch)
    served = serve(gateway)
    yield served
    served.server.close()
    gateway.backend.close()


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
@pytest.mark.parametrize("value", MYSQL_ROUND_TRIP, ids=lambda pair: repr(pair[0]))
def test_a_bound_parameter_comes_back_from_mysql_as_mysql_keeps_it(mysql_endpoint, value, binary):
    """A timestamp keeps its fraction of a second: a plain CAST AS DATETIME rounds it away on MySQL
    and cuts it on MariaDB."""
    sent, returned = value
    with mysql_endpoint.connect() as conn:
        (got,) = conn.execute("SELECT %s AS v", [sent], binary=binary).fetchone()
    assert (type(got), got) == (type(returned), returned)


def test_an_array_parameter_is_refused_on_mysql_with_why(mysql_endpoint):
    with mysql_endpoint.connect() as conn, pytest.raises(psycopg.errors.InvalidTextRepresentation) as refused:
        conn.execute("SELECT id FROM orders WHERE customer_id IN (%s)", [[1, 2]])
    assert "MySQL and MariaDB have no arrays; send each value as a parameter of its own" in str(refused.value)


# ---- writes and transactions -------------------------------------------------------------

WRITES = [
    "INSERT INTO orders VALUES (999, 1, '2025-01-01', 1.00, 'shipped')",
    "UPDATE orders SET total = 0",
    "DELETE FROM orders",
    "DROP TABLE orders",
    "CREATE TABLE stolen AS SELECT * FROM customers",
    "TRUNCATE orders",
    "COPY customers TO STDOUT",
    "WITH gone AS (DELETE FROM orders RETURNING id) SELECT count(*) FROM gone",
]


@pytest.mark.parametrize("sql", WRITES)
def test_a_write_is_refused_before_the_database(endpoint, backend_source, sent_to_database, sql):
    with endpoint.connect() as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match="pseudogate is read-only"):
            conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM orders").fetchone() == (ORDER_COUNT,)
    assert len(sent_to_database) == 1  # the count; the write never reached the database
    if backend_source[0] == "postgres":
        with psycopg.connect(POSTGRES_DSN) as conn:
            assert conn.execute("SELECT count(*) FROM orders").fetchone() == (ORDER_COUNT,)


def test_a_read_write_transaction_is_refused(endpoint):
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("BEGIN READ WRITE")


def test_describe_is_refused_with_the_psql_commands_that_answer_it(endpoint, sent_to_database):
    # From the SQL-errors work: DESCRIBE is answered with the tools that list the columns; a Postgres client
    # has \dt and \d+ for that, not the MCP tools, and gets the feature-not-supported code.
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.FeatureNotSupported) as refused:
        conn.execute("DESCRIBE orders")
    message = refused.value.diag.message_primary
    assert message.startswith("DESCRIBE is not run: pseudogate runs only SELECT queries.")
    assert "Run \\dt to list the tables, or \\d+ with a table's name for its columns." in message
    assert "describe_table" not in message
    assert sent_to_database == []


def test_a_misspelled_column_keeps_the_databases_error_code(endpoint, backend_source):
    # Intent as for date functions above: the gateway's answer replaces the database's message,
    # not the code clients tell errors apart by. Postgres gives 42703 for a missing column.
    if backend_source[0] != "postgres":
        pytest.skip("DuckDB errors carry no SQLSTATE")
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.UndefinedColumn, match="Its columns: id, full_name"):
        conn.execute("SELECT emial FROM customers")


def test_a_transaction_block_fails_and_recovers_as_in_postgres(endpoint, sent_to_database):
    with endpoint.connect(autocommit=False) as conn:
        conn.execute("SELECT 1")
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
        with pytest.raises(psycopg.errors.UndefinedTable):
            conn.execute("SELECT * FROM salaries")
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INERROR
        with pytest.raises(psycopg.errors.InFailedSqlTransaction):
            conn.execute("SELECT 2")
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM customers").fetchone() == (CUSTOMER_COUNT,)
        conn.execute("SAVEPOINT before_mistake")
        with pytest.raises(psycopg.errors.UndefinedTable):
            conn.execute("SELECT * FROM salaries")
        conn.execute("ROLLBACK TO SAVEPOINT before_mistake")
        assert conn.execute("SELECT 3").fetchone() == (3,)
        conn.commit()
    assert not any("BEGIN" in sql.upper() or "SAVEPOINT" in sql.upper() for sql in sent_to_database)


def test_a_query_past_the_time_limit_gets_57014_and_the_session_goes_on(backend_source, monkeypatch, audit_path):
    gateway = open_gateway(*backend_source, "--query-timeout", "1", "--audit-log", str(audit_path), monkeypatch=monkeypatch)
    served = serve(gateway)
    try:
        with served.connect() as conn:
            with pytest.raises(psycopg.errors.QueryCanceled) as stopped:
                in_background(conn.execute, JOIN_OF_FIVE).result(timeout=1 + 2)
            assert conn.execute("SELECT count(*) FROM orders").fetchone() == (ORDER_COUNT,)
    finally:
        served.server.close()
        gateway.backend.close()
        gateway.audit.close()
    assert stopped.value.sqlstate == "57014"
    assert stopped.value.diag.message_primary == stopped_after(1)


# ---- signing in and listening ------------------------------------------------------------


def test_a_wrong_password_is_refused(endpoint):
    with pytest.raises(psycopg.OperationalError, match='password authentication failed for user "agent"'):
        endpoint.connect(password="not-the-password-at-all")


def test_only_scram_is_offered_and_a_forged_proof_is_refused(endpoint):
    client = RawClient(endpoint.server.host, endpoint.server.port)
    client.startup("agent")
    kind, body = client.receive()
    assert (kind, struct.unpack_from("!i", body)[0]) == (b"R", 10)
    assert body[4:].split(b"\x00")[:-2] == [b"SCRAM-SHA-256"]
    client.scram("agent", "not-the-password-at-all", read_offer=False)
    kind, body = client.receive()
    assert kind == b"E" and b"C28P01" in body
    client.close()


def test_serve_pg_needs_a_password_of_sixteen_characters(monkeypatch, caplog):
    def started(server):
        server.close()
        raise AssertionError("serve-pg started serving")

    # A server that starts would otherwise serve until the run times out.
    monkeypatch.setattr(PgServer, "serve_forever", started)
    for value in (None, "fifteen-chars!!"):
        if value is None:
            monkeypatch.delenv(PASSWORD_ENV, raising=False)
        else:
            monkeypatch.setenv(PASSWORD_ENV, value)
        with pytest.raises(SystemExit) as stopped:
            main(["serve-pg", "--demo", "--port", "0"])
        assert stopped.value.code == 2
        assert f"set {PASSWORD_ENV}" in caplog.text
    assert endpoint_password({PASSWORD_ENV: "sixteen-chars!!!"}) == "sixteen-chars!!!"


def _closed_within(sock: socket.socket, seconds: float) -> bool:
    """Whether the server closes this connection within ``seconds``."""
    readable, _, _ = select.select([sock], [], [], seconds)
    if not readable:
        return False
    try:
        return sock.recv(1) == b""
    except ConnectionResetError:
        return True


def test_a_client_that_sends_its_startup_a_byte_at_a_time_is_dropped_at_the_deadline(endpoint, monkeypatch):
    # Review finding: a timeout on each read let a client hold a connection slot without a
    # password by sending a byte every few seconds; the deadline covers the whole sign-in.
    monkeypatch.setattr(pgwire, "AUTH_SECONDS", 1)
    body = struct.pack("!i", 3 << 16) + b"user\x00agent\x00database\x00shop\x00\x00"
    packet = struct.pack("!i", len(body) + 4) + body  # 38 bytes: 11 seconds at 0.3 seconds a byte
    sock = socket.create_connection((endpoint.server.host, endpoint.server.port), timeout=10)
    started = time.monotonic()
    try:
        for byte in packet:
            if _closed_within(sock, 0.3):
                break
            sock.sendall(bytes([byte]))
        else:
            pytest.fail("the whole startup packet went through, a byte at a time, without the connection ending")
        assert time.monotonic() - started < 3
    finally:
        sock.close()


def test_a_client_that_stalls_its_tls_handshake_is_dropped_at_the_deadline(gateway, certificate, monkeypatch):
    # Review finding: the sign-in deadline must cover the TLS handshake too.
    monkeypatch.setattr(pgwire, "AUTH_SECONDS", 1)
    served = serve(gateway, tls=open_tls(*certificate))
    sock = socket.create_connection((served.server.host, served.server.port), timeout=10)
    try:
        sock.sendall(struct.pack("!ii", 8, 80877103))  # SSLRequest
        assert sock.recv(1) == b"S"
        assert _closed_within(sock, 5)
    finally:
        sock.close()
        served.server.close()


def test_serve_pg_says_why_it_could_not_start(demo_duckdb, monkeypatch, tmp_path, caplog):
    # Review finding: a certificate that could not be read was reported as a port it could not listen on.
    def started(server):
        server.close()
        raise AssertionError("serve-pg started serving")

    monkeypatch.setattr(PgServer, "serve_forever", started)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "pseudogate-test-key-0123456789")
    monkeypatch.setenv(PASSWORD_ENV, secrets.token_urlsafe(24))
    missing = tmp_path / "missing.pem"
    saved = tmp_path / "pseudogate.detected.yaml"
    with pytest.raises(SystemExit) as stopped:
        main(["serve-pg", "--duckdb", str(demo_duckdb), "--port", "0", "--detected-file", str(saved),
              "--tls-cert", str(missing), "--tls-key", str(missing)])
    assert stopped.value.code == 2
    assert f"could not load the TLS certificate {missing} and key {missing}" in caplog.text
    assert "could not listen" not in caplog.text
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        with pytest.raises(SystemExit) as stopped:
            main(["serve-pg", "--duckdb", str(demo_duckdb), "--port", str(port), "--detected-file", str(saved)])
    assert stopped.value.code == 2
    assert f"could not listen on 127.0.0.1 port {port}" in caplog.text


def test_serve_pg_reads_the_database_from_pseudogate_source(demo_duckdb, monkeypatch, tmp_path, caplog):
    # Intent: the database can come from PSEUDOGATE_SOURCE, as for the MCP server, and a
    # database that cannot be opened stops serve-pg with one line naming the cause and the fix.
    served = []

    def started(server):
        served.append(sorted(table.name for table in server.gateway.catalog.tables))
        server.close()

    monkeypatch.setattr(PgServer, "serve_forever", started)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "pseudogate-test-key-0123456789")
    monkeypatch.setenv(PASSWORD_ENV, secrets.token_urlsafe(24))
    monkeypatch.setenv(SOURCE_ENV, f"duckdb:{demo_duckdb}")
    main(["serve-pg", "--port", "0", "--detected-file", str(tmp_path / "pseudogate.detected.yaml")])
    assert served == [SERVED]
    missing = tmp_path / "missing.duckdb"
    monkeypatch.setenv(SOURCE_ENV, f"duckdb:{missing}")
    with pytest.raises(SystemExit) as stopped:
        main(["serve-pg", "--port", "0"])
    assert stopped.value.code == 2
    assert f"the DuckDB file {missing} does not exist" in caplog.text
    assert "Traceback" not in caplog.text
    monkeypatch.delenv(SOURCE_ENV)
    with pytest.raises(SystemExit) as stopped:
        main(["serve-pg", "--port", "0"])
    assert stopped.value.code == 2
    assert f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}" in caplog.text
    assert served == [SERVED]


def test_serve_pg_serves_phi_mode(monkeypatch):
    # Intent: serve-pg serves PHI mode, which it refused to start in until its catalog copy
    # followed PHI mode. The clinic demo turns PHI mode on through its config file.
    served = []

    def started(server):
        served.append((server.gateway.phi is not None, server.copy.phi is server.gateway.phi))
        server.close()

    monkeypatch.setattr(PgServer, "serve_forever", started)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
    monkeypatch.setenv(PASSWORD_ENV, secrets.token_urlsafe(24))
    main(["serve-pg", "--demo", "clinic", "--port", "0"])
    main(["serve-pg", "--demo", "--phi", "--port", "0"])
    assert served == [(True, True), (True, True)]


def _lan_address() -> str | None:
    """An address of this computer that is not loopback, when it has one."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # no packet is sent; this only picks the outgoing interface
            address = probe.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def _lan_blocks_inbound(lan: str) -> bool:
    """Whether this computer drops inbound connections to its own LAN address, as a firewall does.

    Tried with a bare listener on 0.0.0.0, so a failure here says nothing about pseudogate.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        try:
            socket.create_connection((lan, listener.getsockname()[1]), timeout=2).close()
        except OSError:
            return True
    return False


def test_it_listens_on_localhost_unless_told_otherwise(demo_duckdb, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "pseudogate-test-key-0123456789")
    monkeypatch.setenv(PASSWORD_ENV, secrets.token_urlsafe(24))
    lan = _lan_address()
    saved = str(tmp_path / "pseudogate.detected.yaml")
    server = build_endpoint(parse_serve_pg_args(["--duckdb", str(demo_duckdb), "--port", "0", "--detected-file", saved]))
    server.start()
    try:
        assert server._socket.getsockname()[0] == "127.0.0.1"
        if lan:
            # Linux refuses the connection; macOS lets it time out.
            with pytest.raises((ConnectionRefusedError, TimeoutError)):
                socket.create_connection((lan, server.port), timeout=2).close()
    finally:
        server.close()
    if lan is None:
        pytest.skip("this computer has no address beyond loopback to try")
    if _lan_blocks_inbound(lan):
        pytest.skip("this computer blocks inbound connections to its own LAN address, even to a bare socket")
    caplog.set_level(logging.WARNING, logger="pseudogate")
    wide = build_endpoint(
        parse_serve_pg_args(["--duckdb", str(demo_duckdb), "--port", "0", "--host", "0.0.0.0", "--detected-file", saved])
    )
    wide.start()
    try:
        socket.create_connection((lan, wide.port), timeout=5).close()
    finally:
        wide.close()
    assert "unencrypted" in caplog.text


# ---- the catalog -------------------------------------------------------------------------


def test_catalog_queries_show_only_the_served_tables(endpoint, sent_to_database):
    with endpoint.connect() as conn:
        tables = conn.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall()
        relations = conn.execute("SELECT relname, relkind FROM pg_catalog.pg_class ORDER BY 1").fetchall()
        columns = conn.execute(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid WHERE c.relname = %s ORDER BY a.attnum",
            ["customers"],
        ).fetchall()
        named = conn.execute("SELECT version(), current_database()")
        assert [d.name for d in named.description] == ["version", "current_database"]
    assert [t for (t,) in tables] == SERVED
    assert relations == [(name, "r") for name in SERVED]
    assert columns[:3] == [("id", "integer"), ("full_name", "text"), ("email", "text")]
    assert sent_to_database == []


def test_a_set_returning_functions_alias_names_its_column_as_in_postgres(endpoint):
    # psql's \d indexes an array with the alias of generate_series, as here.
    with endpoint.connect() as conn:
        rows = conn.execute(
            "SELECT (ARRAY[10, 20, 30])[s] FROM pg_catalog.generate_series(1, 2) s, pg_catalog.pg_class c "
            "WHERE c.relname = 'customers' ORDER BY 1"
        ).fetchall()
    assert rows == [(10,), (20,)]


@pytest.mark.parametrize(
    "sql",
    ["SELECT * FROM pg_stats", "SELECT relname FROM pg_class, customers", "SELECT * FROM pg_catalog.pg_largeobject"],
)
def test_a_catalog_relation_the_copy_lacks_or_mixed_with_data_is_refused(endpoint, sent_to_database, sql):
    with endpoint.connect() as conn, pytest.raises(psycopg.errors.UndefinedTable, match=r"Run \\dt"):
        conn.execute(sql)
    assert sent_to_database == []


@pytest.fixture
def unserved_schema(postgres_demo):
    """A schema the reader role can read but pseudogate does not serve."""
    from conftest import READER_ROLE

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS pseudogate_unserved CASCADE")
        conn.execute("CREATE SCHEMA pseudogate_unserved")
        conn.execute("CREATE TABLE pseudogate_unserved.payroll (person text, salary int)")
        conn.execute("INSERT INTO pseudogate_unserved.payroll VALUES ('Ana Farah', 90000)")
        conn.execute(f"GRANT USAGE ON SCHEMA pseudogate_unserved TO {READER_ROLE}")
        conn.execute(f"GRANT SELECT ON pseudogate_unserved.payroll TO {READER_ROLE}")
    yield "pseudogate_unserved"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA pseudogate_unserved CASCADE")


def test_a_postgres_schema_that_is_not_served_stays_hidden(unserved_schema, postgres_demo, monkeypatch, tmp_path):
    gateway = open_gateway("postgres", postgres_demo, "--audit-log", str(tmp_path / "a.jsonl"), monkeypatch=monkeypatch)
    served = serve(gateway)
    try:
        with served.connect() as conn:
            names = conn.execute(
                "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace ORDER BY 2"
            ).fetchall()
            schemas = conn.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
            with pytest.raises(psycopg.errors.UndefinedTable):
                conn.execute("SELECT * FROM pseudogate_unserved.payroll")
    finally:
        served.server.close()
        gateway.backend.close()
    assert names == [("public", name) for name in SERVED]
    assert schemas == [("public",)]


# ---- the audit log -----------------------------------------------------------------------


def test_every_statement_gets_one_audit_line_without_values(endpoint, audit_path, raw_personal_values):
    with endpoint.connect(application_name="nightly-report") as conn:
        conn.execute("SELECT full_name, email FROM customers WHERE id = %s", [7])
        conn.execute("SELECT relname FROM pg_class")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM orders")
        conn.execute("SET application_name = 'renamed'")
    text = audit_path.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert [(line["tool"], line["outcome"], line["reason"], line["client"]) for line in lines] == [
        ("postgres", "ok", None, "nightly-report"),
        ("postgres-catalog", "ok", None, "nightly-report"),
        ("postgres", "refused", "read-only", "nightly-report"),
        ("postgres-session", "ok", None, "renamed"),
    ]
    assert lines[0]["sql"] == "SELECT full_name, email FROM customers WHERE id = 7"
    assert lines[0]["token_kinds"] == ["EMAIL", "PERSON"]
    assert lines[1]["rewritten_sql"] is None and lines[1]["rows"] == len(SERVED)
    assert not [value for value in raw_personal_values if value in text]


def test_a_statement_the_endpoint_refuses_itself_gets_an_audit_line(endpoint, audit_path, sent_to_database):
    # Review finding: these refusals reached the client but wrote no audit line.
    client = RawClient(endpoint.server.host, endpoint.server.port)
    client.startup("agent")
    client.scram("agent", endpoint.password)
    client.until(b"Z")
    client.send(b"P", b"\x00SELECT 1; DELETE FROM orders\x00" + struct.pack("!h", 0))
    client.send(b"S")
    client.until(b"Z")
    client.send(b"P", b"one\x00SELECT $1::int\x00" + struct.pack("!h", 0))
    client.send(b"B", b"\x00one\x00" + struct.pack("!hhh", 0, 0, 0))  # no value for $1
    client.send(b"S")
    statements = [
        "SET client_encoding TO 'LATIN1'",
        "SHOW wal_level",
        "SAVEPOINT early",
        "BEGIN ISOLATION LEVEL SOMETIMES",
        "BEGIN",
        "SELECT * FROM salaries",
        "SELECT count(*) FROM orders",
        "ROLLBACK",
    ]
    for sql in statements:
        client.until(b"Z")
        client.send(b"Q", sql.encode() + b"\x00")
    client.until(b"Z")
    # lo_open (oid 952), as libpq's large-object calls send it: two int4 arguments in binary.
    arguments = struct.pack("!ii", 4, 16385) + struct.pack("!ii", 4, 0x40000)  # the object's oid, INV_READ
    client.send(b"F", struct.pack("!ihhh", 952, 1, 1, 2) + arguments + struct.pack("!h", 1))
    replies = client.until(b"Z")
    client.close()
    assert [kind for kind, _ in replies] == [b"E", b"Z"]
    lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert [(line["tool"], line["outcome"], line["reason"], line["sql"]) for line in lines] == [
        ("postgres-session", "refused", "statements", "SELECT 1; DELETE FROM orders"),
        ("postgres-session", "refused", "parameter", "SELECT $1::int"),
        ("postgres-session", "refused", "setting", "SET client_encoding TO 'LATIN1'"),
        ("postgres-session", "refused", "setting", "SHOW wal_level"),
        ("postgres-session", "refused", "transaction", "SAVEPOINT early"),
        ("postgres-session", "refused", "parse", "BEGIN ISOLATION LEVEL SOMETIMES"),
        ("postgres-session", "ok", None, "BEGIN"),
        ("postgres", "refused", "unknown-table", "SELECT * FROM salaries"),
        ("postgres-session", "refused", "failed-transaction", "SELECT count(*) FROM orders"),
        ("postgres-session", "ok", None, "ROLLBACK"),
        ("postgres-session", "refused", "function-call", "-- function call message for the function with oid 952"),
    ]
    assert sent_to_database == []


# ---- the extended protocol, message by message ------------------------------------------


def test_a_named_statement_is_described_and_its_portal_read_in_batches(endpoint, gateway, sent_to_database):
    client = RawClient(endpoint.server.host, endpoint.server.port)
    client.startup("agent")
    client.scram("agent", endpoint.password)
    client.until(b"Z")
    sql = "SELECT id FROM orders WHERE customer_id = $1 ORDER BY id"
    client.send(b"P", b"top\x00" + sql.encode() + b"\x00" + struct.pack("!hi", 1, 23))
    client.send(b"D", b"Stop\x00")
    client.send(b"B", b"rows\x00top\x00" + struct.pack("!hhi", 0, 1, 1) + b"7" + struct.pack("!h", 0))
    client.send(b"E", b"rows\x00" + struct.pack("!i", 5))
    client.send(b"E", b"rows\x00" + struct.pack("!i", 0))
    client.send(b"S")
    replies = client.until(b"Z")
    kinds = [kind for kind, _ in replies]
    assert kinds == [b"1", b"t", b"T", b"2"] + [b"D"] * 5 + [b"s"] + [b"D"] * 7 + [b"C", b"Z"]
    assert replies[1][1] == struct.pack("!hi", 1, 23)  # one parameter, an integer
    assert replies[-2][1] == b"SELECT 12\x00"  # customer 7's twelve orders
    client.close()
    # Review finding: describing the statement ran it in full, which BigQuery bills; it reads no rows now.
    described = "SELECT id FROM orders WHERE customer_id = CAST(NULL AS INT) ORDER BY id LIMIT 0"
    executed = "SELECT id FROM orders WHERE customer_id = 7 ORDER BY id"
    assert sent_to_database == [rewrite(sql, gateway.catalog, max_rows=gateway.max_rows).sql for sql in (described, executed)]


def test_several_statements_in_one_parse_are_refused_until_sync(endpoint, sent_to_database):
    client = RawClient(endpoint.server.host, endpoint.server.port)
    client.startup("agent")
    client.scram("agent", endpoint.password)
    client.until(b"Z")
    client.send(b"P", b"\x00SELECT 1; DELETE FROM orders\x00" + struct.pack("!h", 0))
    client.send(b"B", b"\x00\x00" + struct.pack("!hhh", 0, 0, 0))
    client.send(b"E", b"\x00" + struct.pack("!i", 0))
    client.send(b"S")
    replies = client.until(b"Z")
    assert [kind for kind, _ in replies] == [b"E", b"Z"]
    assert b"C42601" in replies[0][1] and b"cannot insert multiple commands" in replies[0][1]
    assert sent_to_database == []
    client.close()


# ---- free text and TLS -------------------------------------------------------------------


def test_free_text_is_cleaned_through_the_endpoint(backend_source, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway(*backend_source, "--clean-free-text", monkeypatch=monkeypatch)
    served = serve(gateway)
    try:
        with served.connect() as conn:
            (note,) = conn.execute("SELECT note FROM support_notes WHERE id = 1").fetchone()
    finally:
        served.server.close()
        gateway.backend.close()
    phone = expected_token("PHONE", TOP_CUSTOMER["phone"])
    assert note == f"{KENJI} called from {phone} about a late parcel. Send the update to {KENJI_EMAIL}."



# Intent: without the presidio extra, the value scan finds the email address and phone number in
# the demo note by fixed patterns, and serve-pg returns their tokens, refuses a filter on the note
# and describes it as text whose names come back as stored.
def test_without_presidio_the_endpoint_cleans_the_note_and_says_names_stay(presidio_missing, endpoint, gateway, monkeypatch):
    sent = watch_database(gateway, monkeypatch)
    with endpoint.connect() as conn:
        (note,) = conn.execute("SELECT note FROM support_notes WHERE id = 1").fetchone()
        (described,) = conn.execute(
            "SELECT col_description(c.oid, a.attnum) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE c.relname = 'support_notes' AND a.attname = 'note'"
        ).fetchone()
        before = list(sent)
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="pseudogate cleans"):
            conn.execute("SELECT id FROM support_notes WHERE note LIKE '%kenji%'")
        assert sent == before
    phone = expected_token("PHONE", TOP_CUSTOMER["phone"])
    assert note == f"Kenji Bauer called from {phone} about a late parcel. Send the update to {KENJI_EMAIL}."
    assert described.startswith(  # then the column's own comment
        "Email addresses, phone numbers, card numbers, IP addresses, street addresses, secrets, and birth dates "
        "and IDs with explicit cues inside this text come back as tokens; names come back as stored."
    )


@pytest.fixture
def detected_endpoint(backend_source, monkeypatch, detector):
    """The demo served without --clean-free-text: value detection finds support_notes.note."""
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    served = serve(gateway)
    yield served, gateway
    served.server.close()
    gateway.backend.close()


@pytest.mark.parametrize("name", RAW_TEXT_QUERIES)
def test_a_query_that_computes_on_a_detected_text_column_is_refused_through_the_endpoint(
    detected_endpoint, backend_source, monkeypatch, name
):
    served, gateway = detected_endpoint
    forms = RAW_TEXT_QUERIES[name]
    sql = forms[-1] if backend_source[0] == "postgres" else forms[0]
    sent = watch_database(gateway, monkeypatch)
    with served.connect() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
        conn.execute(sql)
    assert "pseudogate cleans" in str(refused.value)
    assert sent == []


def test_a_substr_of_a_detected_text_column_is_cut_from_the_cleaned_text_through_the_endpoint(detected_endpoint):
    served, _ = detected_endpoint
    with served.connect() as conn:
        row = conn.execute(
            "SELECT substr(note, 80, 12) AS e1, substr(note, 92, 12) AS e2 FROM support_notes WHERE id = 1"
        ).fetchone()
    assert row == (KENJI_NOTE[79:91], KENJI_NOTE[91:103])

@pytest.fixture
def certificate(tmp_path) -> tuple[str, str]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed to make a test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
         "-days", "1", "-subj", "/CN=localhost"],
        check=True, capture_output=True,
    )
    return str(cert), str(key)


def test_with_a_certificate_clients_must_use_tls(gateway, certificate):
    served = serve(gateway, tls=open_tls(*certificate))
    try:
        with served.connect(sslmode="require") as conn:
            assert conn.pgconn.ssl_in_use
            assert conn.execute("SELECT email FROM customers WHERE id = 7").fetchone() == (KENJI_EMAIL,)
        with pytest.raises(psycopg.OperationalError, match="requires an encrypted connection"):
            served.connect(sslmode="disable")
    finally:
        served.server.close()


# ---- PHI mode ----------------------------------------------------------------------------
# Intent: serve-pg serves PHI mode with a catalog copy that follows it: removed and withheld
# columns are not listed, and each changed column is listed with the type its values come back
# as, so psql's \d, pgjdbc and Metabase describe what a query returns.

# The demo clinic's patients as PHI mode serves them without the phi extra, read from the rules
# in test_phi.py: stand-ins, year groups, age groups and 3-digit ZIP codes are text, and a yes
# or no or a public code keeps its type. sex, street_address, city,
# county, photo, intake and notes never come back.
PATIENTS_AS_SERVED = [
    ("id", "text"), ("mrn", "text"), ("first_name", "text"), ("last_name", "text"), ("full_name", "text"),
    ("ssn", "text"), ("drivers_license", "text"), ("birth_date", "text"), ("age", "text"), ("state", "VARCHAR"),
    ("zip", "text"), ("email", "text"), ("phone", "text"), ("fax", "text"), ("primary_provider_id", "text"),
    ("deceased", "boolean"), ("death_date", "text"), ("employer", "text"),
]
# How each backend's catalog names the clinic's VARCHAR: DuckDB's VARCHAR has no length, as text.
VARCHAR = {"duckdb": "text", "postgres": "character varying"}


@pytest.fixture
def clinic_endpoint(clinic_source, monkeypatch):
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    served = serve(gateway)
    yield served, clinic_source[0], gateway
    served.server.close()
    gateway.backend.close()


def listed_columns(conn, table: str) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid WHERE c.relname = %s AND a.attnum > 0 ORDER BY a.attnum",
        [table],
    ).fetchall()


def described_types(endpoint: Endpoint, sql: str) -> list[tuple[str, int]]:
    """(name, type oid) of each column a Describe of the prepared statement announces, before any row is read."""
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        client.send(b"P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!h", 0))
        client.send(b"D", b"S\x00")
        client.send(b"S")
        replies = dict(client.until(b"Z"))
    finally:
        client.close()
    body = replies[b"T"]
    fields, at = [], 2
    for _ in range(struct.unpack("!h", body[:2])[0]):
        end = body.index(b"\x00", at)
        name = body[at:end].decode()
        oid = struct.unpack("!i", body[end + 7:end + 11])[0]  # after the table oid and column number
        fields.append((name, oid))
        at = end + 19
    return fields


def described_parameter_types(endpoint: Endpoint, sql: str) -> list[int]:
    """The type oid a Describe of the prepared statement announces for each parameter, sent untyped."""
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        client.send(b"P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!h", 0))
        client.send(b"D", b"S\x00")
        client.send(b"S")
        replies = dict(client.until(b"Z"))
    finally:
        client.close()
    count = struct.unpack("!h", replies[b"t"][:2])[0]
    return list(struct.unpack(f"!{count}i", replies[b"t"][2:]))


def message_fields(body: bytes) -> dict[str, str]:
    """The fields of an ErrorResponse or NoticeResponse, by their one-letter codes."""
    return {field[:1].decode(): field[1:].decode() for field in body.split(b"\x00") if field}


def notices_on_sign_in(endpoint: Endpoint) -> list[dict[str, str]]:
    """The fields of each notice the endpoint sends between sign-in and its first ReadyForQuery."""
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        replies = client.until(b"Z")
    finally:
        client.close()
    return [message_fields(body) for kind, body in replies if kind == b"N"]


def test_phi_catalog_lists_only_the_served_columns_typed_as_they_come_back(clinic_endpoint, monkeypatch):
    served, backend, gateway = clinic_endpoint
    sent_to_database = watch_database(gateway, monkeypatch)
    expected = [(name, VARCHAR[backend] if kind == "VARCHAR" else kind) for name, kind in PATIENTS_AS_SERVED]
    with served.connect() as conn:
        columns = listed_columns(conn, "patients")
        named = conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = 'patients' ORDER BY ordinal_position"
        ).fetchall()
        (count,) = conn.execute("SELECT relnatts FROM pg_class WHERE relname = 'patients'").fetchone()
    assert columns == expected
    assert named == expected
    assert count == len(expected)
    assert sent_to_database == []


CLINIC_TABLES = ["providers", "patients", "visits", "coverage", "devices", "portal_logins", "transport"]


@pytest.mark.parametrize("extra", [False, True], ids=["without-phi-extra", "with-phi-extra"])
def test_each_phi_column_comes_back_as_the_type_the_catalog_lists(clinic_source, monkeypatch, extra):
    # With the extra, the cleaner rewrites every row; it has to keep the database's types, or a
    # year is announced as bigint while the catalog lists integer.
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch, finder=Marks() if extra else None)
    if gateway.scan:
        gateway.scan.join()
    served = serve(gateway)
    try:
        with served.connect() as conn:
            for table in CLINIC_TABLES:
                sql = f"SELECT * FROM {table}"
                listed = conn.execute(
                    "SELECT a.attname, a.atttypid FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                    "WHERE c.relname = %s AND a.attnum > 0 ORDER BY a.attnum",
                    [table],
                ).fetchall()
                read = [(column.name, column.type_code) for column in conn.execute(sql).description]
                assert (table, read) == (table, listed)
                assert (table, described_types(served, sql)) == (table, listed)
    finally:
        served.server.close()
        gateway.backend.close()


def test_phi_values_come_back_through_the_endpoint_as_run_query_returns_them(clinic_endpoint):
    served, _, gateway = clinic_endpoint
    sql = "SELECT id, full_name, birth_date, age, zip, deceased, death_date FROM patients"
    expected = sorted(table_rows(gateway.run_query(sql)))
    with served.connect() as conn:
        for binary in (False, True):
            rows = conn.cursor(binary=binary).execute(sql).fetchall()
            assert sorted([["NULL" if v is None else str(v) for v in row] for row in rows]) == expected
        stand_in, age = expected[0][1], expected[0][3]
        assert conn.execute("SELECT age FROM patients WHERE full_name = %s", [stand_in]).fetchall() == [(age,)]


def test_phi_column_descriptions_say_what_each_column_comes_back_as(clinic_endpoint):
    served, _, gateway = clinic_endpoint
    comes_back_as = {row[0]: row[2] for row in table_rows(gateway.describe_table("patients").split("\n\n")[0])}
    with served.connect() as conn:
        described = conn.execute(
            "SELECT a.attname, col_description(c.oid, a.attnum) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid WHERE c.relname = 'patients' AND a.attnum > 0"
        ).fetchall()
    assert dict(described) == {name: f"PHI mode: {comes_back_as[name]}." for name, _ in PATIENTS_AS_SERVED}
    assert "1936" in dict(described)["birth_date"]  # the birth-year cutoff on the test clock


def test_a_column_phi_mode_hides_is_refused_as_a_missing_column_pointing_at_d_plus(clinic_endpoint, monkeypatch):
    served, _, gateway = clinic_endpoint
    sent_to_database = watch_database(gateway, monkeypatch)
    with served.connect() as conn, pytest.raises(psycopg.errors.UndefinedColumn) as refused:
        conn.execute("SELECT street_address FROM patients")
    message = refused.value.diag.message_primary
    assert message.startswith("street_address is removed in PHI mode")
    assert "Run \\d+ with the table's name" in message
    assert "describe_table" not in message
    assert sent_to_database == []


# Intent: in PHI mode a Postgres client is told what the MCP server tells every agent, that
# identifiers are made-up stand-ins, in one notice when it connects, which psql prints.
def test_a_phi_mode_client_is_told_on_connecting_that_identifiers_are_made_up(clinic_endpoint):
    served, _, _ = clinic_endpoint
    assert notices_on_sign_in(served) == [{
        "S": "NOTICE", "V": "NOTICE", "C": "00000",
        "M": "pseudogate serves this database in PHI mode. Identifiers come back as made-up stand-ins: "
             "never contact, look up or act on them as real people.",
    }]


def test_a_client_outside_phi_mode_gets_no_notice_on_connecting(endpoint):
    assert notices_on_sign_in(endpoint) == []


@pytest.fixture
def clinic_cleaned(clinic_source, monkeypatch):
    """The clinic served in PHI mode with the phi extra, its model replaced by a stand-in that marks one name."""
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch, finder=Marks(Tybalt="PERSON"))
    if gateway.scan:
        gateway.scan.join()
    served = serve(gateway)
    yield served, gateway
    served.server.close()
    gateway.backend.close()


def test_with_the_phi_extra_cleaned_text_and_json_are_listed_and_described_as_text(clinic_cleaned):
    served, gateway = clinic_cleaned
    sql = "SELECT sex, intake, notes FROM patients"
    nephew = gateway.phi.fakes.for_token(gateway.key.token("PERSON", "Tybalt"))
    with served.connect() as conn:
        listed = [column for column in listed_columns(conn, "patients") if column[0] in ("sex", "intake", "notes")]
        notes = {row[2] for row in conn.cursor(binary=True).execute(sql).fetchall()}
    assert listed == [("sex", "text"), ("intake", "text"), ("notes", "text")]
    assert described_types(served, sql) == [("sex", 25), ("intake", 25), ("notes", 25)]
    # This test checks that the stand-in reached the client; test_phi_text.py owns the grouped year.
    assert any(note and note.startswith(f"Lives with nephew {nephew}; prefers morning calls") for note in notes)


@pytest.fixture
def checkpoints(tmp_path, monkeypatch):
    """A LangGraph-style checkpoint table on DuckDB, served in PHI mode with the phi extra."""
    db = tmp_path / "checkpoints.duckdb"
    blob = packb([packed_message({"type": "human", "content": "Seen by Zebadiah Quux"})])
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE checkpoints (thread_id VARCHAR, type VARCHAR, checkpoint BLOB, metadata JSON)")
        con.execute(
            "INSERT INTO checkpoints VALUES ('thread-1', 'msgpack', ?, ?)",
            [blob, json.dumps({"writer": "Zebadiah Quux"})],
        )
    config = tmp_path / "pseudogate.yaml"
    config.write_text('detect: "off"\n')
    gateway = open_clinic("duckdb", str(db), "--phi", monkeypatch=monkeypatch, config=config,
                          finder=Marks(**{"Zebadiah Quux": "PERSON"}))
    served = serve(gateway)
    yield served, gateway
    served.server.close()
    gateway.backend.close()


def test_a_cleaned_checkpoint_blob_and_json_are_listed_and_read_as_text(checkpoints):
    # Before, a Describe announced the blob as bytea, then its cleaned JSON text was sent as one.
    served, gateway = checkpoints
    sql = "SELECT type, checkpoint, metadata FROM checkpoints"  # a row whose type says msgpack is decoded
    writer = gateway.phi.fakes.for_token(gateway.key.token("PERSON", "Zebadiah Quux"))
    with served.connect() as conn:
        listed = listed_columns(conn, "checkpoints")
        cursor = conn.cursor(binary=True)
        cursor.execute(sql, prepare=True)
        _, checkpoint, metadata = cursor.fetchone()
    assert listed == [("thread_id", "text"), ("type", "text"), ("checkpoint", "text"), ("metadata", "text")]
    assert described_types(served, sql) == [("type", 25), ("checkpoint", 25), ("metadata", 25)]
    assert json.loads(checkpoint)[0]["content"] == f"Seen by {writer}"
    assert json.loads(metadata) == {"writer": writer}


class HeldFinder(Marks):
    """Marks each listed word, once the test lets it answer."""

    def __init__(self, **kinds: str):
        super().__init__(**kinds)
        self.go = threading.Event()

    def find_batch(self, texts):
        assert self.go.wait(10), "the test never let the finder answer"
        return super().find_batch(texts)


def test_the_catalog_follows_a_column_the_value_scan_removes(tmp_path, monkeypatch):
    # PHI mode's value scan runs after start, so the copy is refilled when it removes a column.
    db = tmp_path / "intake.duckdb"
    places = ["4410 Larkspur Hollow Rd", "88 Kestrevar Lane", "12 Gwendraith Court"]
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE intake (visit INTEGER, remark VARCHAR)")
        # Every row is a first visit: a different number in each row would come back as a record number's stand-ins.
        con.executemany("INSERT INTO intake VALUES (?, ?)", [(1, place) for place in places])
    config = tmp_path / "pseudogate.yaml"
    config.write_text('detect: "values"\n')
    finder = HeldFinder(**{place: "ADDRESS" for place in places})
    gateway = open_clinic("duckdb", str(db), "--phi", monkeypatch=monkeypatch, config=config, finder=finder, join=False)
    served = serve(gateway)
    try:
        with served.connect() as conn:
            scanning = listed_columns(conn, "intake")
            finder.go.set()
            gateway.scan.join()
            scanned = listed_columns(conn, "intake")
    finally:
        finder.go.set()
        served.server.close()
        gateway.backend.close()
    assert scanning == [("visit", "integer"), ("remark", "text")]
    assert scanned == [("visit", "integer")]


# ---- catalog reloads ---------------------------------------------------------------------
# Intent (the plan's "endpoint refresh" part): once pseudogate read the catalog again while it
# ran, serve-pg's catalog copy still listed the tables read at startup. Now the copy is rebuilt
# between statements when the catalog changes: \dt and \d list a new table or column once its
# value check ends, typed as it comes back, a dropped one leaves, a prepared statement naming a
# dropped column gets the error Postgres gives, and PHI mode's copy keeps listing only the
# columns it serves. A DuckDB file cannot change while pseudogate holds it, so these run on
# Postgres, and they call the reload instead of waiting for it. The data is the made-up demo
# shop and clinic.

# orders in src/pseudogate/demo/shop.sql, as psql's \d lists it on Postgres.
ORDERS_AS_LISTED = [
    ("id", "integer"), ("customer_id", "integer"), ("ordered_on", "date"), ("total", "numeric"),
    ("status", "character varying"),
]


def psql_columns(endpoint: Endpoint, table: str) -> list[tuple[str, str]]:
    """(name, type) of each column psql's \\d lists for a table."""
    return [tuple(line.split("|")[:2]) for line in psql(endpoint, rf"\d {table}").splitlines()]


def psql_tables(endpoint: Endpoint) -> list[str]:
    """The table names psql's \\dt lists."""
    return [line.split("|")[1] for line in psql(endpoint, r"\dt").splitlines()]


@dataclass
class HeldSamples:
    entered: threading.Event  # a value check began to sample a table
    release: threading.Event  # set by the test to let it read


def hold_samples(monkeypatch) -> HeldSamples:
    """Hold each value-check sample of a Postgres table until the test releases it."""
    held = HeldSamples(threading.Event(), threading.Event())
    sample = PostgresBackend.sample

    def holding(self, table, columns, rows, **options):
        held.entered.set()
        assert held.release.wait(10), "the test never released the sample"
        return sample(self, table, columns, rows, **options)

    monkeypatch.setattr(PostgresBackend, "sample", holding)
    return held


@pytest.fixture
def reloading_endpoint(postgres_demo, monkeypatch):
    """serve-pg over the demo shop on Postgres, with what the test needs to read the catalog again."""
    gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
    served = serve(gateway)
    yield served, gateway
    served.server.close()
    gateway.backend.close()


@pytest.fixture
def checking_endpoint(postgres_demo, monkeypatch, detector):
    """As reloading_endpoint, with value checks on and each sample held until the test releases it."""
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
    served = serve(gateway)
    held = hold_samples(monkeypatch)
    yield served, gateway, held
    held.release.set()
    served.server.close()
    gateway.backend.close()


@needs_psql
def test_a_column_added_after_a_reload_is_listed_by_backslash_d(checking_endpoint):
    served, gateway, held = checking_endpoint
    # payee matches no name rule, so only the value check finds the person in it.
    as_owner(f"ALTER TABLE orders ADD COLUMN payee VARCHAR DEFAULT '{TOP_CUSTOMER['full_name']}'")
    try:
        gateway.refresh.reload()
        assert held.entered.wait(10)
        while_checking = psql_columns(served, "orders")
        held.release.set()
        gateway.scan.join()
        checked = psql_columns(served, "orders")
    finally:
        held.release.set()
        as_owner("ALTER TABLE orders DROP COLUMN payee")
    assert while_checking == ORDERS_AS_LISTED
    assert checked == ORDERS_AS_LISTED + [("payee", "text")]  # PERSON tokens are text


@needs_psql
def test_a_new_table_is_listed_only_after_its_check(checking_endpoint):
    served, gateway, held = checking_endpoint
    as_owner(
        "CREATE TABLE refunds AS SELECT o.id, o.customer_id, c.full_name AS payee "
        "FROM orders o JOIN customers c ON c.id = o.customer_id",
        GRANT.format("refunds"),
    )
    try:
        gateway.refresh.reload()
        assert held.entered.wait(10)
        while_checking = psql_tables(served)
        held.release.set()
        gateway.scan.join()
        checked = psql_tables(served)
        described = psql_columns(served, "refunds")
    finally:
        held.release.set()
        as_owner("DROP TABLE refunds")
    assert while_checking == SERVED
    assert checked == sorted(SERVED + ["refunds"])
    assert described == [("id", "integer"), ("customer_id", "integer"), ("payee", "text")]


@needs_psql
def test_a_table_dropped_after_a_reload_leaves_backslash_dt(postgres_demo, monkeypatch):
    as_owner(
        "ALTER TABLE orders ADD COLUMN gift_note VARCHAR DEFAULT 'Happy birthday'",
        "CREATE TABLE gift_wraps AS SELECT 1 AS id, 'red' AS colour",
        GRANT.format("gift_wraps"),
    )
    gateway = served = None
    try:
        gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
        served = serve(gateway)
        tables, columns = psql_tables(served), psql_columns(served, "orders")
        as_owner("ALTER TABLE orders DROP COLUMN gift_note", "DROP TABLE gift_wraps")
        gateway.refresh.reload()
        tables_after, columns_after = psql_tables(served), psql_columns(served, "orders")
    finally:
        as_owner("ALTER TABLE orders DROP COLUMN IF EXISTS gift_note", "DROP TABLE IF EXISTS gift_wraps")
        if served is not None:
            served.server.close()
        if gateway is not None:
            gateway.backend.close()
    assert tables == sorted(SERVED + ["gift_wraps"])
    assert columns == ORDERS_AS_LISTED + [("gift_note", "character varying")]
    assert tables_after == SERVED
    assert columns_after == ORDERS_AS_LISTED


def test_a_reload_keeps_the_oid_of_each_table_listed_before(reloading_endpoint):
    """psql's \\d reads a table's oid in one query and its columns by that oid in the next. carts
    sorts before customers, so had the copy numbered the tables afresh, customers' oid would have
    gone to carts, and a \\d customers across the reload would have listed carts' columns."""
    served, gateway = reloading_endpoint
    with served.connect() as conn:
        before = dict(conn.execute("SELECT relname, oid FROM pg_class").fetchall())
        as_owner("CREATE TABLE carts AS SELECT 1 AS id, 7 AS customer_id", GRANT.format("carts"))
        try:
            gateway.refresh.reload()
            after = dict(conn.execute("SELECT relname, oid FROM pg_class").fetchall())
        finally:
            as_owner("DROP TABLE carts")
    assert sorted(before) == SERVED
    assert {name: after[name] for name in before} == before
    assert after["carts"] not in before.values()


def test_a_prepared_statement_naming_a_dropped_column_gets_42703(postgres_demo, monkeypatch):
    as_owner("ALTER TABLE orders ADD COLUMN gift_note VARCHAR DEFAULT 'Happy birthday'")
    gateway = served = None
    sql = "SELECT gift_note FROM orders WHERE id = %s"
    try:
        gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
        served = serve(gateway)
        with served.connect() as conn:
            first = conn.execute(sql, [1000], prepare=True).fetchall()
            as_owner("ALTER TABLE orders DROP COLUMN gift_note")
            gateway.refresh.reload()
            with pytest.raises(psycopg.errors.UndefinedColumn) as dropped:
                conn.execute(sql, [1000], prepare=True)
            counted = conn.execute("SELECT count(*) FROM orders").fetchone()
    finally:
        as_owner("ALTER TABLE orders DROP COLUMN IF EXISTS gift_note")
        if served is not None:
            served.server.close()
        if gateway is not None:
            gateway.backend.close()
    assert first == [("Happy birthday",)]
    assert dropped.value.sqlstate == "42703"
    assert counted == (ORDER_COUNT,)


def test_a_described_statement_whose_columns_changed_gets_0a000(reloading_endpoint):
    """Postgres refuses a prepared statement whose result changed since its Describe, with these
    words and routine, which pgjdbc reads to prepare it again. Rows sent by the old description
    would carry a column the client was never told of."""
    served, gateway = reloading_endpoint
    client = RawClient(served.server.host, served.server.port)
    try:
        client.startup("agent")
        client.scram("agent", served.password)
        client.until(b"Z")
        client.send(b"P", b"star\x00SELECT * FROM orders WHERE id = 1000\x00" + struct.pack("!h", 0))
        client.send(b"D", b"Sstar\x00")
        client.send(b"S")
        described = dict(client.until(b"Z"))
        as_owner("ALTER TABLE orders ADD COLUMN gift_note VARCHAR DEFAULT 'Happy birthday'")
        gateway.refresh.reload()
        client.send(b"B", b"\x00star\x00" + struct.pack("!hhh", 0, 0, 0))  # no formats, parameters or result formats
        client.send(b"E", b"\x00" + struct.pack("!i", 0))
        client.send(b"S")
        executed = client.until(b"Z")
        client.send(b"Q", b"SELECT count(*) FROM orders\x00")
        counted = dict(client.until(b"Z"))
    finally:
        client.close()
        as_owner("ALTER TABLE orders DROP COLUMN IF EXISTS gift_note")
    assert struct.unpack("!h", described[b"T"][:2]) == (len(ORDERS_AS_LISTED),)
    assert [kind for kind, _ in executed] == [b"2", b"E", b"Z"]
    error = message_fields(executed[1][1])
    assert (error["C"], error["M"], error["R"]) == ("0A000", "cached plan must not change result type", "RevalidateCachedQuery")
    assert counted[b"D"][6:].decode() == str(ORDER_COUNT)  # after the row's column count and the value's length


def test_a_described_statement_whose_column_types_follow_its_parameters_runs(endpoint):
    """From the review of the 0A000 check: a Describe binds every parameter as NULL, and Execute
    binds the typed values, so a column whose type follows a parameter is typed differently by
    the two with nothing changed in the catalog. Such a statement, as Npgsql prepares and pgjdbc
    sends with a typed parameter, kept getting 0A000, also when prepared again."""
    client = RawClient(endpoint.server.host, endpoint.server.port)
    sql = b"SELECT $1 AS n, total * $2 AS doubled FROM orders WHERE id = 1000"
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        client.send(b"P", b"typed\x00" + sql + b"\x00" + struct.pack("!hii", 2, 23, 701))  # int4, float8
        client.send(b"D", b"Styped\x00")
        client.send(b"S")
        client.until(b"Z")
        values = b"".join(struct.pack("!i", len(value)) + value for value in (b"7", b"2"))
        client.send(b"B", b"\x00typed\x00" + struct.pack("!hh", 0, 2) + values + struct.pack("!h", 0))
        client.send(b"E", b"\x00" + struct.pack("!i", 0))
        client.send(b"S")
        executed = client.until(b"Z")
    finally:
        client.close()
    assert [kind for kind, _ in executed] == [b"2", b"D", b"C", b"Z"], executed
    row, at = [], 2  # after the row's column count
    for _ in range(struct.unpack("!h", executed[1][1][:2])[0]):
        size = struct.unpack("!i", executed[1][1][at:at + 4])[0]
        row.append(executed[1][1][at + 4:at + 4 + size].decode())
        at += 4 + size
    assert row[0] == "7"
    assert float(row[1]) == pytest.approx(316.42)  # order 1000's total, 158.21 in shop.sql, times 2


def test_a_describe_announces_the_type_a_typed_parameter_gives_a_column(endpoint):
    """A Describe bound every parameter as an untyped NULL, so total * $1 with a float8
    parameter was announced as numeric and $1 as text, while Execute sent doubles and integers."""
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        client.send(b"P", b"typed\x00SELECT total * $1 AS doubled, $2 AS n FROM orders\x00" + struct.pack("!hii", 2, 701, 23))
        client.send(b"D", b"Styped\x00")
        client.send(b"S")
        body = dict(client.until(b"Z"))[b"T"]
    finally:
        client.close()
    fields, at = [], 2
    for _ in range(struct.unpack("!h", body[:2])[0]):
        end = body.index(b"\x00", at)
        fields.append((body[at:end].decode(), struct.unpack("!i", body[end + 7:end + 11])[0]))
        at = end + 19
    assert fields == [("doubled", 701), ("n", 23)]


@needs_psql
def test_a_phi_mode_reload_keeps_a_removed_column_out_of_the_catalog(postgres_clinic, monkeypatch):
    gateway = open_phi_clinic(postgres_clinic, monkeypatch)
    served = serve(gateway)
    # address2 is a street address, which PHI mode removes; the phone comes back as stand-ins.
    as_owner(
        f"ALTER TABLE {CLINIC_SCHEMA}.patients ADD COLUMN address2 VARCHAR DEFAULT 'Apt 4B', "
        "ADD COLUMN emergency_contact_phone VARCHAR DEFAULT '(202) 555-0147'"
    )
    try:
        before = psql_columns(served, "patients")
        gateway.refresh.reload()
        gateway.scan.join()
        after = psql_columns(served, "patients")
        with served.connect() as conn:
            named = [row[0] for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'patients'"
            ).fetchall()]
    finally:
        as_owner(f"ALTER TABLE {CLINIC_SCHEMA}.patients DROP COLUMN address2, DROP COLUMN emergency_contact_phone")
        served.server.close()
        gateway.backend.close()
    read = {column.name: column.change for column in gateway.catalog.find("patients").columns}
    assert read["address2"] == phi.REMOVED  # the reload read it, and PHI mode removed it
    assert after == before + [("emergency_contact_phone", "text")]
    assert "address2" not in named


# ---- pgjdbc and Metabase -----------------------------------------------------------------
# Intent: pgjdbc (the JDBC driver) and Metabase, a BI tool, were tried against serve-pg, and
# each statement here failed until the fix it tests. fixtures/clients holds statements as they
# reached serve-pg from pgjdbc 42.7.15's DatabaseMetaData and from Metabase 0.66's sync, with
# Metabase's bound values written in.

CLIENTS = Path(__file__).parent / "fixtures" / "clients"


def client_statement(name: str, schema: str = "main") -> str:
    """A captured statement, for the served schema: the captures were made on DuckDB's main."""
    return (CLIENTS / name).read_text(encoding="utf-8").replace("'main'", f"'{schema}'")


def test_pgjdbc_reads_keys_and_indexes(endpoint, sent_to_database):
    with endpoint.connect() as conn:
        keys = conn.execute(client_statement("pgjdbc-get-primary-keys.sql"))
        indexes = conn.execute(client_statement("pgjdbc-get-index-info.sql"))
        # getIndexInfo reads this first, and fails when pg_settings has no such row.
        index_keys = conn.execute("SELECT setting FROM pg_catalog.pg_settings WHERE name='max_index_keys'").fetchall()
        expanded = conn.execute(
            "SELECT (information_schema._pg_expandarray(ARRAY[30, 10, 20])).x, "
            "(information_schema._pg_expandarray(ARRAY[30, 10, 20])).n"
        ).fetchall()
    assert [d.name for d in keys.description] == ["TABLE_CAT", "TABLE_SCHEM", "TABLE_NAME", "COLUMN_NAME", "KEY_SEQ", "PK_NAME"]
    assert [d.name for d in indexes.description][:6] == [
        "TABLE_CAT", "TABLE_SCHEM", "TABLE_NAME", "NON_UNIQUE", "INDEX_QUALIFIER", "INDEX_NAME",
    ]
    assert index_keys == [("32",)]  # PostgreSQL's INDEX_MAX_KEYS
    assert expanded == [(30, 1), (10, 2), (20, 3)]  # each element with its position, as PostgreSQL 16 gives them
    assert sent_to_database == []


def test_metabase_sync_lists_the_served_tables_readable_and_their_columns(endpoint, gateway, backend_source, sent_to_database):
    schema = gateway.catalog.search_schemas[0]
    with endpoint.connect() as conn:
        privileges = conn.execute(client_statement("metabase-table-privileges.sql", schema)).fetchall()
        tables = conn.execute(client_statement("metabase-tables.sql", schema)).fetchall()
        fields = conn.execute(client_statement("metabase-fields.sql", schema)).fetchall()
    # role, schema, table, then update, select, insert and delete: readable, never writable.
    assert privileges == [(None, schema, table, False, True, False, False) for table in SERVED]
    # schema, name, type, description, estimated row count: the copy holds no row counts.
    assert [(row[:3], row[4]) for row in tables] == [((schema, table, "TABLE"), None) for table in SERVED]
    assert tables[SERVED.index("orders")][3] == "One row per order."  # its description in the demo's dbt manifest
    customers = [(row[0], row[1]) for row in fields if row[4] == "customers"]
    # shop.sql's columns, with the personal ones as text, since their values come back as tokens.
    # city is a VARCHAR, which Postgres lists as varchar and DuckDB, whose VARCHAR has no length, as text.
    city = "varchar" if backend_source[0] == "postgres" else "text"
    assert customers == [
        ("id", "int4"), ("full_name", "text"), ("email", "text"), ("phone", "text"),
        ("birth_date", "text"), ("city", city), ("signed_up_on", "date"),
    ]
    comment = next(row[6] for row in fields if row[4] == "customers" and row[0] == "full_name")
    assert comment.startswith("Comes back as a token (PERSON_...).")
    assert sent_to_database == []


def test_jdbc_session_statements_are_answered_and_read_write_refused(endpoint, sent_to_database):
    with endpoint.connect() as conn:
        # pgjdbc's setTransactionIsolation, and the getTransactionIsolation Metabase's pool calls.
        isolation = conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        shown = conn.execute("SHOW TRANSACTION ISOLATION LEVEL").fetchall()
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match="pseudogate is read-only"):
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        with conn.transaction():
            in_block = conn.execute("SET TRANSACTION READ ONLY")
    assert isolation.statusmessage == "SET" and in_block.statusmessage == "SET"
    assert shown == [("read committed",)]
    assert sent_to_database == []


@pytest.mark.parametrize(
    "statements, answer",
    [
        (['SAVEPOINT "before"', 'ROLLBACK TO SAVEPOINT "before"'], None),  # pgjdbc's setSavepoint("before")
        (["SAVEPOINT Mixed", "RELEASE SAVEPOINT mixed"], None),
        (['SAVEPOINT "Mixed"', "ROLLBACK TO mixed"], 'savepoint "mixed" does not exist'),  # as in PostgreSQL
        (["SHOW TimeZone"], [("UTC",)]),
        (["DISCARD ALL"], None),
    ],
    ids=["quoted", "folded", "case-kept-when-quoted", "show-mixed-case", "discard-all"],
)
def test_names_after_savepoint_show_and_discard_are_read_as_postgres_reads_them(endpoint, statements, answer):
    with endpoint.connect(autocommit=statements[0] == "DISCARD ALL") as conn:
        for sql in statements[:-1]:
            conn.execute(sql)
        if isinstance(answer, str):
            with pytest.raises(psycopg.errors.InvalidSavepointSpecification, match=answer):
                conn.execute(statements[-1])
        else:
            last = conn.execute(statements[-1])
            assert (last.fetchall() if last.description else None) == answer


def test_an_untyped_parameter_takes_the_type_postgres_would_give_it(endpoint):
    statements = {
        "SELECT id FROM orders WHERE customer_id = $1 AND ordered_on >= $2 AND total > $3 LIMIT $4": [
            23, 1082, 1700, 20,  # int4 and date and numeric columns in shop.sql, then LIMIT's bigint
        ],
        "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.id IN ($1, $2) "
        "AND o.ordered_on BETWEEN $3 AND $4": [23, 23, 1082, 1082],
        "SELECT CAST($1 AS date), $2::timestamp": [1082, 1114],
        "SELECT id FROM customers WHERE email = $1": [25],  # a personal column is text: it holds tokens
    }
    # psycopg's binary build holds the GIL while describe_prepared waits, which would stop this in-process server.
    client = RawClient(endpoint.server.host, endpoint.server.port)
    client.startup("agent")
    client.scram("agent", endpoint.password)
    client.until(b"Z")
    for sql, oids in statements.items():
        client.send(b"P", b"\x00" + sql.encode() + b"\x00" + struct.pack("!h", 0))
        client.send(b"D", b"S\x00")
        client.send(b"S")
        replies = dict(client.until(b"Z"))
        assert b"E" not in replies, replies[b"E"]
        count = struct.unpack("!h", replies[b"t"][:2])[0]
        assert list(struct.unpack(f"!{count}i", replies[b"t"][2:])) == oids, sql
    client.close()


UTC = datetime.timezone.utc


@pytest.mark.parametrize(
    "sql, sent, expected",
    [
        # pgjdbc's setDate sends a date with the JVM's zone offset and no type.
        ("SELECT count(*) FROM orders WHERE ordered_on >= %s", "2025-03-01 -08", "orders-from-march"),
        # A timestamp without time zone ignores the zone; with one, it is the instant the offset names.
        ("SELECT CAST(%s AS timestamp)", "2025-03-01 12:34:56-08", datetime.datetime(2025, 3, 1, 12, 34, 56)),
        (
            "SELECT CAST(%s AS timestamptz)",
            "2025-03-01 -08",
            datetime.datetime(2025, 3, 1, 8, 0, tzinfo=UTC),
        ),
    ],
    ids=["date-column", "timestamp", "timestamptz"],
)
def test_a_date_sent_with_a_zone_is_read_as_postgres_reads_it(endpoint, gateway, sql, sent, expected):
    if expected == "orders-from-march":
        counted = table_rows(gateway.run_query("SELECT count(*) FROM orders WHERE ordered_on >= DATE '2025-03-01'"))
        expected = int(counted[0][0])
    with endpoint.connect() as conn:
        assert conn.execute(sql, [sent]).fetchone() == (expected,)


def test_pg_settings_shows_this_sessions_settings(endpoint):
    with endpoint.connect() as conn:
        conn.execute("SET application_name TO 'renamed'")
        rows = conn.execute(
            "SELECT name, setting FROM pg_catalog.pg_settings WHERE name IN ('application_name', 'max_index_keys') ORDER BY 1"
        ).fetchall()
    assert rows == [("application_name", "renamed"), ("max_index_keys", "32")]


# ---- a minimal client, for messages psycopg does not send on its own --------------------


class RawClient:
    def __init__(self, host: str, port: int):
        self.sock = socket.create_connection((host, port), timeout=10)

    def close(self) -> None:
        self.sock.close()

    def send(self, kind: bytes, body: bytes = b"") -> None:
        self.sock.sendall(kind + struct.pack("!i", len(body) + 4) + body)

    def startup(self, user: str) -> None:
        body = struct.pack("!i", 3 << 16) + b"user\x00" + user.encode() + b"\x00database\x00shop\x00\x00"
        self.sock.sendall(struct.pack("!i", len(body) + 4) + body)

    def _exactly(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("server closed the connection")
            data += chunk
        return data

    def receive(self) -> tuple[bytes, bytes]:
        kind = self._exactly(1)
        length = struct.unpack("!i", self._exactly(4))[0]
        return kind, self._exactly(length - 4)

    def until(self, last: bytes) -> list[tuple[bytes, bytes]]:
        replies = []
        while True:
            replies.append(self.receive())
            if replies[-1][0] == last:
                return replies

    def scram(self, user: str, password: str, read_offer: bool = True) -> None:
        """SCRAM-SHA-256 as RFC 5802 describes it, from the server's AuthenticationSASL on."""
        if read_offer:
            kind, _ = self.receive()
            assert kind == b"R"
        nonce = base64.b64encode(secrets.token_bytes(18)).decode()
        first_bare = f"n=,r={nonce}"
        first = ("n,," + first_bare).encode()
        self.send(b"p", b"SCRAM-SHA-256\x00" + struct.pack("!i", len(first)) + first)
        kind, body = self.receive()
        server_first = body[4:].decode()
        fields = dict(part.split("=", 1) for part in server_first.split(","))
        salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(fields["s"]), int(fields["i"]))
        client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
        final_bare = f"c=biws,r={fields['r']}"
        message = f"{first_bare},{server_first},{final_bare}".encode()
        signature = hmac.new(hashlib.sha256(client_key).digest(), message, hashlib.sha256).digest()
        proof = base64.b64encode(bytes(a ^ b for a, b in zip(client_key, signature))).decode()
        self.send(b"p", f"{final_bare},p={proof}".encode())


def test_a_secret_named_column_is_left_out_of_the_catalog_and_refused_through_the_endpoint(
    tmp_path, monkeypatch, backend_source
):
    """Intent: a column named like api_key is hidden on the Postgres endpoint too (README, Unlabelled columns)."""
    if backend_source[0] != "duckdb":
        pytest.skip("a scratch DuckDB file holds the made-up table")
    with duckdb.connect(str(tmp_path / "apps.duckdb")) as con:
        con.execute("CREATE TABLE apps (id INTEGER, status VARCHAR, api_key VARCHAR)")
        con.execute("INSERT INTO apps VALUES (1, 'open', 'pg-demo-key-7f3a')")
    gateway = open_gateway("duckdb", str(tmp_path / "apps.duckdb"), monkeypatch=monkeypatch)
    served = serve(gateway)
    sent_to_database = watch_database(gateway, monkeypatch)
    try:
        with served.connect() as conn:
            columns = [name for name, _ in listed_columns(conn, "apps")]
            named = [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'apps' ORDER BY ordinal_position"
            ).fetchall()]
            (count,) = conn.execute("SELECT relnatts FROM pg_class WHERE relname = 'apps'").fetchone()
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="owner hid"):
                conn.execute("SELECT api_key FROM apps")
            assert conn.execute("SELECT * FROM apps").fetchall() == [(1, "open")]
    finally:
        served.server.close()
        gateway.backend.close()
    assert columns == named == ["id", "status"]
    assert count == 2
    assert not any("SELECT api_key" in sql for sql in sent_to_database)
