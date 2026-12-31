"""Stored infinities must stay distinct from finite Python endpoints."""

import datetime
import struct

import anyio
import duckdb
import pytest
from mcp import Client

from conftest import open_gateway, table_rows
from pseudogate import pgtypes
from pseudogate.server import build_server

SQL = "SELECT id, d, t FROM periods ORDER BY id"


@pytest.fixture
def periods(tmp_path, monkeypatch):
    db = tmp_path / "periods.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE periods(id INTEGER, d DATE, t TIMESTAMP);
            INSERT INTO periods VALUES
              (1, '-infinity', '-infinity'),
              (2, '0001-01-01', '0001-01-01 00:00:00'),
              (3, NULL, NULL),
              (4, '9999-12-31', '9999-12-31 23:59:59.999999'),
              (5, 'infinity', 'infinity'),
              (6, '2024-02-29', '2024-02-29 01:02:03.000004')
        """)
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\nvalue_hints: true\nrefresh_minutes: 0\n")
    gateway = open_gateway("duckdb", str(db), "--config", str(config), monkeypatch=monkeypatch)
    try:
        yield gateway
    finally:
        gateway.backend.close()


def test_agent_sees_infinity_separately_from_real_dates(periods):
    async def check():
        async with Client(build_server(periods)) as client:
            schema = await client.call_tool("schema", {})
            assert "range:-infinity..infinity" in schema.content[0].text
            reply = await client.call_tool("run_query", {"sql": SQL})
            assert not reply.is_error
            assert table_rows(reply.content[0].text) == [
                ["1", "-infinity", "-infinity"],
                ["2", "0001-01-01", "0001-01-01T00:00:00"],
                ["3", "NULL", "NULL"],
                ["4", "9999-12-31", "9999-12-31T23:59:59.999999"],
                ["5", "infinity", "infinity"],
                ["6", "2024-02-29", "2024-02-29T01:02:03.000004"],
            ]
    anyio.run(check)


def test_typed_dates_keep_their_postgres_encoding(periods):
    result = periods.query(SQL, "run_query")
    assert result.columns == ["id", "d", "t"]
    assert result.types == ["INTEGER", "DATE", "TIMESTAMP"]
    assert result.rows[1] == (2, datetime.date.min, datetime.datetime.min)
    assert result.rows[2] == (3, None, None)
    assert result.rows[3] == (4, datetime.date.max, datetime.datetime.max)
    assert result.rows[5][2].microsecond == 4
    for i, oid, width in [(1, 1082, 32), (2, 1114, 64)]:
        values = [row[i] for row in result.rows]
        assert pgtypes.column_oid("duckdb", result.types[i], values) == oid
        for pos, finite, label, code in [(0, 1, "-infinity", -(2**(width-1))),
                                          (4, 3, "infinity", 2**(width-1)-1)]:
            assert pgtypes.text_value(values[pos], oid) == label
            data = pgtypes.binary_value(values[pos], oid)
            assert data == struct.pack(">i" if width == 32 else ">q", code)
            assert data != pgtypes.binary_value(values[finite], oid)


def test_protected_query_keeps_repeated_aliases(tmp_path, monkeypatch):
    db = tmp_path / "protected.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE sales(email VARCHAR, d DATE)")
        con.execute("INSERT INTO sales VALUES ('demo@example.org', 'infinity')")
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\nvalue_hints: false\nrefresh_minutes: 0\n")
    gateway = open_gateway("duckdb", str(db), "--config", str(config), monkeypatch=monkeypatch)
    try:
        result = gateway.query("SELECT email AS x, d AS x, d AS x_1 FROM sales", "run_query")
        assert result.columns == ["x", "x", "x_1"]
        assert "demo@example.org" not in str(result.rows)
        assert [str(v) for v in result.rows[0][1:]] == ["infinity", "infinity"]
    finally:
        gateway.backend.close()


def test_temporal_results_keep_limit_order_and_labels(periods):
    sql = "SELECT t AS moment, d AS day FROM periods ORDER BY id DESC"
    result = periods.query(sql, "run_query", max_rows=2)
    assert result.columns == ["moment", "day"] and result.truncated
    assert len(result.rows) == 2 and [str(v) for v in result.rows[1]] == ["infinity", "infinity"]
    empty = periods.query(sql, "run_query", max_rows=0)
    assert empty.rows == [] and empty.types == result.types


@pytest.mark.parametrize("binary", [False, True])
def test_postgres_client_receives_temporal_sentinels(periods, binary):
    from test_pg_endpoint import serve

    endpoint = serve(periods)
    try:
        with endpoint.connect() as conn, conn.cursor(binary=binary) as cursor:
            cursor.execute(SQL)
            # Check the wire payload before a Python date loader encounters infinity.
            result = cursor.pgresult
            assert [result.ftype(i) for i in (1, 2)] == [1082, 1114]
            for field, size in [(1, 4), (2, 8)]:
                assert result.fformat(field) == int(binary)
                assert result.get_value(0, field) == (b"\x80" + bytes(size - 1) if binary else b"-infinity")
                assert result.get_value(2, field) is None
                assert result.get_value(4, field) == (b"\x7f" + b"\xff" * (size - 1) if binary else b"infinity")
                assert result.get_value(4, field) != result.get_value(3, field)
    finally:
        endpoint.server.close()


def test_two_portal_pages_preserve_infinities_without_replaying(periods, monkeypatch):
    from conftest import watch_database
    from test_pg_endpoint import RawClient, serve

    sent = watch_database(periods, monkeypatch)
    endpoint = serve(periods)
    client = RawClient(endpoint.server.host, endpoint.server.port)
    try:
        client.startup("agent")
        client.scram("agent", endpoint.password)
        client.until(b"Z")
        client.send(b"P", b"dates\x00" + SQL.encode() + b"\x00" + struct.pack("!h", 0))
        client.send(b"D", b"Sdates\x00")
        client.send(b"B", b"rows\x00dates\x00" + struct.pack("!hhh", 0, 0, 0))
        for count in (3, 0):
            client.send(b"E", b"rows\x00" + struct.pack("!i", count))
        client.send(b"S")
        replies = client.until(b"Z")
        assert [kind for kind, _ in replies] == [
            b"1", b"t", b"T", b"2", b"D", b"D", b"D", b"s", b"D", b"D", b"D", b"C", b"Z",
        ]
        rows = [data for kind, data in replies if kind == b"D"]
        assert rows[0].count(b"-infinity") == 2 and rows[4].count(b"infinity") == 2
        assert len(sent) == 2 and "LIMIT 0" in sent[0]
    finally:
        client.close()
        endpoint.server.close()


def test_date_and_bound_values_share_one_evaluation():
    from pseudogate.backends import DuckDBBackend

    calls = []

    def record(i):
        calls.append(i)
        return i

    with duckdb.connect() as connection:
        connection.create_function("record_row", record, ["BIGINT"], "BIGINT", side_effects=True)
        result = DuckDBBackend._fetch_result(
            connection, "SELECT record_row(i) AS id, DATE 'infinity' AS d FROM range(?) r(i) ORDER BY i",
            [3], 3,
        )
    assert sorted(calls) == [0, 1, 2]
    assert [str(row[1]) for row in result.rows] == ["infinity"] * 3
