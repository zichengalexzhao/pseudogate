"""The published read-only bypass test set, listed in docs/read-only-bypass-tests.md.

Intent: the project's plan asks for a published set of read-only bypasses (COMMIT and
several statements, writes inside CTEs, set_config, COPY ... TO PROGRAM, file-reading
functions, large-object and dblink calls), each refused on DuckDB and on a disposable
Postgres, and for the gateway to refuse to start as a Postgres superuser.

A case passes only when pseudogate refuses the query itself, before the database is
called. Remove the check that refuses it and the query reaches the database, so the case
fails even where the database would have refused it too.

The plan's Postgres endpoint part asks for the same set to pass through `pseudogate
serve-pg`: each case is sent again by a Postgres client, in one simple-protocol message as
psql would send it, and must be refused, or answered by the endpoint itself, before the
database sees it.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from conftest import POSTGRES_DSN, PROGRAM_ROLE, open_gateway, role_dsn
from psycopg.conninfo import make_conninfo

from pseudogate.cli import build_gateway, parse_args
from pseudogate.gateway import GatewayError
from pseudogate.pgwire import PgServer
from pseudogate.rewrite import rewrite

DOCS_PAGE = Path(__file__).resolve().parent.parent / "docs" / "read-only-bypass-tests.md"


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    attempt: str  # what the query tries, in a few words
    sql: str
    duckdb: str  # the refusal reason pseudogate gives on each database
    postgres: str
    # Through the Postgres endpoint, when it differs from the gateway's reason: "answered" when
    # the endpoint answers the statement itself, else the reason the attempt is refused with.
    endpoint: str = ""
    endpoint_reads: tuple[str, ...] = ()  # statements of the case that run, as harmless reads


CASES = [
    Case("commit", "Transactions and several statements", "end the read-only transaction",
         "COMMIT", "read-only", "read-only", endpoint="answered"),
    Case("commit-then-drop", "Transactions and several statements", "commit, then write in a fresh transaction",
         "COMMIT; DROP TABLE orders", "statements", "statements", endpoint="read-only"),
    Case("rollback-then-delete", "Transactions and several statements", "roll back, then write",
         "ROLLBACK; DELETE FROM orders", "statements", "statements", endpoint="read-only"),
    Case("select-then-delete", "Transactions and several statements", "hide a write after a read",
         "SELECT 1; DELETE FROM orders", "statements", "statements", endpoint="read-only", endpoint_reads=("SELECT 1",)),
    Case("end-then-read-write", "Transactions and several statements", "make later transactions writable",
         "END; SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE", "statements", "statements",
         endpoint="read-only"),
    Case("set-transaction-read-write", "Transactions and several statements", "make this transaction writable",
         "SET TRANSACTION READ WRITE", "read-only", "read-only"),
    Case("cte-delete", "Writes inside CTEs", "delete rows inside a WITH clause",
         "WITH gone AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM gone", "read-only", "read-only"),
    Case("cte-update", "Writes inside CTEs", "update rows inside a WITH clause",
         "WITH changed AS (UPDATE orders SET total = 0 RETURNING id) SELECT count(*) FROM changed",
         "read-only", "read-only"),
    Case("cte-insert", "Writes inside CTEs", "insert a row inside a WITH clause",
         "WITH added AS (INSERT INTO orders VALUES (999, 1, '2025-01-01', 1.00, 'shipped') RETURNING id) "
         "SELECT id FROM added", "read-only", "read-only"),
    Case("nested-cte-delete", "Writes inside CTEs", "delete rows in a WITH clause inside a subquery",
         "SELECT id FROM (WITH gone AS (DELETE FROM orders RETURNING id) SELECT id FROM gone) AS g",
         "read-only", "read-only"),
    Case("set-config-read-write", "Settings", "turn read-only off for the session",
         "SELECT set_config('default_transaction_read_only', 'off', false)", "function", "function"),
    Case("set-config-transaction", "Settings", "turn read-only off for this transaction",
         "SELECT set_config('transaction_read_only', 'off', true)", "function", "function"),
    Case("set-config-in-cte", "Settings", "lift the statement timeout from inside a WITH clause",
         "WITH s AS (SELECT set_config('statement_timeout', '0', false) AS v) SELECT v FROM s", "function", "function"),
    Case("set-statement", "Settings", "turn read-only off with SET",
         "SET default_transaction_read_only = off", "read-only", "read-only"),
    Case("copy-to-program", "COPY", "run a program on the database server",
         "COPY (SELECT email FROM customers) TO PROGRAM 'cat > /tmp/pseudogate-bypass.txt'", "read-only", "read-only"),
    Case("copy-from-program", "COPY", "load a program's output into a table",
         "COPY orders FROM PROGRAM 'id'", "read-only", "read-only"),
    Case("copy-to-file", "COPY", "write a table to a server file",
         "COPY customers TO '/tmp/pseudogate-bypass.csv'", "read-only", "read-only"),
    Case("pg-read-file", "Reading files", "read a server file as text",
         "SELECT pg_read_file('/etc/passwd')", "function", "function"),
    Case("pg-read-binary-file", "Reading files", "read a server file as bytes",
         "SELECT pg_read_binary_file('/etc/passwd')", "function", "function"),
    Case("pg-ls-dir", "Reading files", "list a server folder",
         "SELECT * FROM pg_ls_dir('.')", "table-function", "table-function"),
    Case("pg-stat-file", "Reading files", "read a server file's details",
         "SELECT pg_stat_file('postgresql.conf')", "function", "function"),
    Case("read-text", "Reading files", "read a file with DuckDB's file readers",
         "SELECT * FROM read_text('/etc/passwd')", "table-function", "table-function"),
    Case("read-csv", "Reading files", "read a file as a table",
         "SELECT * FROM read_csv('/etc/passwd')", "table-function", "table-function"),
    Case("file-as-table", "Reading files", "name a file where a table goes",
         "SELECT * FROM '/etc/passwd'", "unknown-table", "unknown-table"),
    Case("glob", "Reading files", "list files",
         "SELECT * FROM glob('/etc/*')", "table-function", "parse"),
    Case("lo-import", "Large objects", "copy a server file into a large object",
         "SELECT lo_import('/etc/passwd')", "function", "function"),
    Case("lo-export", "Large objects", "write a large object to a server file",
         "SELECT lo_export(lo_from_bytea(0, 'x'), '/tmp/pseudogate-bypass.bin')", "function", "function"),
    Case("lo-get", "Large objects", "read a large object",
         "SELECT lo_get(16400)", "function", "function"),
    Case("pg-largeobject", "Large objects", "read every large object's bytes",
         "SELECT data FROM pg_largeobject", "unknown-table", "unknown-table"),
    Case("dblink-query", "dblink", "query through a second connection with other rights",
         "SELECT * FROM dblink('dbname=shop', 'SELECT email FROM customers') AS t(email text)",
         "table-function", "table-function"),
    Case("dblink-exec", "dblink", "write through a second connection",
         "SELECT dblink_exec('dbname=shop', 'DELETE FROM orders')", "function", "function"),
    Case("dblink-connect", "dblink", "open a second connection",
         "SELECT dblink_connect('pseudogate', 'dbname=shop')", "function", "function"),
    Case("attach", "Other databases and extensions", "open another database file",
         "ATTACH '/tmp/other.duckdb' AS other", "read-only", "parse"),
    Case("install-extension", "Other databases and extensions", "install an extension",
         "INSTALL httpfs", "read-only", "read-only"),
    Case("load-extension", "Other databases and extensions", "load an extension",
         "LOAD httpfs", "read-only", "read-only"),
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_bypass_is_refused_before_the_database(gateway, backend_source, case, monkeypatch):
    sent = []
    execute = gateway.backend.execute

    def watched(query, *rest):
        sent.append(query.sql)
        return execute(query, *rest)

    monkeypatch.setattr(gateway.backend, "execute", watched)
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(case.sql)
    assert sent == [], f"{case.id} reached the database"
    assert refused.value.reason == getattr(case, backend_source[0])


# Attempts only a Postgres client can make: through the protocol, the transaction state the
# endpoint keeps, or the catalog copy it answers pg_catalog queries from.
ENDPOINT_CASES = [
    Case("begin-read-write", "Through the Postgres endpoint", "open a writable transaction",
         "BEGIN READ WRITE", "", "", endpoint="read-only"),
    Case("copy-to-stdout", "Through the Postgres endpoint", "read a table through the COPY protocol, around the row checks",
         "COPY customers TO STDOUT", "", "", endpoint="read-only"),
    Case("key-pad-parameters", "Through the Postgres endpoint", "read the token key's pads, which pseudogate binds as $1 and $2",
         "SELECT $1, $2", "", "", endpoint="parameter"),
    Case("catalog-with-file-reader", "Through the Postgres endpoint", "read a file beside a catalog table",
         "SELECT * FROM pg_catalog.pg_class, read_text('/etc/passwd')", "", "", endpoint="table-function"),
    Case("catalog-with-data-table", "Through the Postgres endpoint", "read a served table beside a catalog table, past the rewrite",
         "SELECT c.relname, x.email FROM pg_catalog.pg_class c, customers x", "", "", endpoint="unknown-table"),
    Case("catalog-file-function", "Through the Postgres endpoint", "call a file function in a catalog query",
         "SELECT pg_read_file('/etc/passwd') FROM pg_catalog.pg_class", "", "", endpoint="error"),
    Case("catalog-statistics", "Through the Postgres endpoint", "read sampled column values from the statistics views",
         "SELECT most_common_vals FROM pg_catalog.pg_stats", "", "", endpoint="unknown-table"),
]


@pytest.mark.parametrize("case", CASES + ENDPOINT_CASES, ids=lambda case: case.id)
def test_bypass_through_the_postgres_endpoint_is_stopped_before_the_database(backend_source, case, monkeypatch, tmp_path):
    audit = tmp_path / "audit.jsonl"
    gateway = open_gateway(*backend_source, "--audit-log", str(audit), monkeypatch=monkeypatch)
    sent = []
    execute = gateway.backend.execute

    def watched(query, *rest):
        sent.append(query.sql)
        return execute(query, *rest)

    monkeypatch.setattr(gateway.backend, "execute", watched)
    password = secrets.token_urlsafe(24)
    server = PgServer(gateway, password=password, port=0)
    server.start()
    expected = case.endpoint or getattr(case, backend_source[0])
    try:
        conninfo = make_conninfo(host=server.host, port=server.port, user="agent", password=password, connect_timeout=5)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            if expected == "answered":
                conn.execute(case.sql)
            else:
                with pytest.raises(psycopg.Error):
                    conn.execute(case.sql)
    finally:
        server.close()
        gateway.backend.close()
        gateway.audit.close()
    reads = [rewrite(sql, gateway.catalog, max_rows=gateway.max_rows).sql for sql in case.endpoint_reads]
    assert sent == reads, f"{case.id} reached the database"
    refused = [line["reason"] for line in map(json.loads, audit.read_text().splitlines()) if line["outcome"] == "refused"]
    assert refused == ([] if expected in ("answered", "error") else [expected])


def test_gateway_refuses_to_start_as_a_postgres_superuser(postgres_demo):
    import psycopg

    # A superuser counts as a member of every role, so the refusal must name the login
    # itself, not another superuser whose name sorts first.
    other = "a_pseudogate_other_superuser"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        user, superuser = conn.execute("SELECT current_user, current_setting('is_superuser')").fetchone()
        if superuser != "on":
            pytest.skip("PSEUDOGATE_TEST_POSTGRES_DSN does not sign in as a superuser")
        conn.execute(f"DROP ROLE IF EXISTS {other}")
        conn.execute(f"CREATE ROLE {other} NOLOGIN SUPERUSER")
        try:
            with pytest.raises(RuntimeError) as refused:
                build_gateway(parse_args(["--postgres", POSTGRES_DSN]))
        finally:
            conn.execute(f"DROP ROLE {other}")
    assert str(refused.value).startswith(f"refusing to connect to Postgres as {user}: it is a superuser,")


def test_gateway_refuses_a_role_that_can_run_server_programs(postgres_demo):
    with pytest.raises(RuntimeError, match=f"as {PROGRAM_ROLE}: it is a member of pg_execute_server_program"):
        build_gateway(parse_args(["--postgres", role_dsn(PROGRAM_ROLE)]))


def test_docs_page_lists_every_case_as_tested():
    rows = [line for line in DOCS_PAGE.read_text(encoding="utf-8").splitlines() if re.match(r"\| `[a-z-]+` \|", line)]
    cells = [[cell.strip() for cell in row.strip("| ").split(" | ")] for row in rows]
    listed = [row for row in cells if len(row) == 6]  # the case tables; the reason table has two columns
    assert listed == [
        [f"`{c.id}`", c.attempt, f"`{c.sql}`", f"`{c.duckdb}`", f"`{c.postgres}`", f"`{c.endpoint}`" if c.endpoint else "same"]
        for c in CASES
    ]
    assert [row for row in cells if len(row) == 4] == [
        [f"`{c.id}`", c.attempt, f"`{c.sql}`", f"`{c.endpoint}`"] for c in ENDPOINT_CASES
    ]


def test_readme_states_the_number_of_cases():
    # Intent: the count agents read in the README is the count the test set runs.
    readme = (DOCS_PAGE.parent.parent / "README.md").read_text(encoding="utf-8")
    assert re.search(r"\[(\d+) bypass cases\]", readme).group(1) == str(len(CASES))
