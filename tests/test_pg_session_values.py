"""Prepared statements against a real DuckDB file, including the minimum supported driver."""
import datetime
import decimal
import struct

import duckdb
import pytest

from pseudogate import pgtypes
from pseudogate.backends import DuckDBBackend
from pseudogate.gateway import Gateway
from pseudogate.pgsession import PgError, Session
from pseudogate.tokens import TokenKey


@pytest.fixture
def session(tmp_path):
    path = str(tmp_path / "cases.duckdb")
    with duckdb.connect(path) as db:
        db.execute("""
            CREATE TABLE labels(id INTEGER, code VARCHAR, n INTEGER);
            INSERT INTO labels VALUES (1,'001',9),(2,'1',9),(3,'0001',9),(4,'002',1);
            CREATE TABLE numbers(id INTEGER, code INTEGER);
            INSERT INTO numbers VALUES (1,1),(2,1),(3,1),(4,2);
            CREATE TABLE spans(id INTEGER, delta INTERVAL, slot TIMETZ, plain TIME);
            INSERT INTO spans VALUES
              (1, INTERVAL '2 days', TIMETZ '12:34:56.123456+05:45:17', TIME '12:34:56'),
              (2, NULL, TIMETZ '12:34:56.123456-03:30:17', NULL), (3,NULL,NULL,NULL);
            CREATE TABLE money_cases(id INTEGER, amount DECIMAL(38,9));
            INSERT INTO money_cases VALUES (1,12345678901234567890123456789.123456780),
                (2,12345678901234567890123456789.123456781);
            CREATE TABLE invoice(id INTEGER, amount DECIMAL(22,3));
            INSERT INTO invoice VALUES (1,9007199254740992.009),(2,9007199254740992.010),
                (3,9007199254740992.011),(4,9223372036854775808.000);
            CREATE TABLE periods(id INTEGER, d DATE, ts TIMESTAMP);
            INSERT INTO periods VALUES
                (1,'-infinity','-infinity'),(2,'1999-12-31','1999-12-31 23:59:59.999999'),
                (3,NULL,NULL),(4,'2000-01-02','2000-01-01 00:00:00.000001'),(5,'infinity','infinity');
            CREATE TABLE events(id INTEGER, posted_at TIMESTAMPTZ);
            INSERT INTO events VALUES (11,'2025-01-15 23:59:59.123456+00'),(43,'2025-01-16 07:59:59.123456+00');
        """)
    backend = DuckDBBackend(path)
    try:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(b"k" * 32), max_rows=3)
        yield Session(gateway, None, user="demo", application_name="test", pid=1)
    finally:
        backend.close()


def run(session, sql, values, oids=None, binary=False):
    stmt = session.prepare(sql, oids, extended=True)
    return session.run(stmt, session.bind(stmt, values, [int(binary)]))


@pytest.mark.parametrize("condition", ["code = $1 OR n = $1", "n = $1 OR code = $1"])
def test_conflicting_inference(session, condition):
    sql = f"SELECT id FROM labels WHERE {condition}"
    with pytest.raises(PgError) as err:
        session.prepare(sql, extended=True)
    assert err.value.code == "42P08"
    assert session.prepare(sql, [25], extended=True).param_oids == [25]


def test_shadowed_alias(session):
    sql = ("SELECT x.id FROM labels AS x WHERE x.code = $1 AND x.id IN "
           "(SELECT x.id FROM numbers AS x WHERE x.code = $2) ORDER BY x.id")
    assert session.prepare(sql, extended=True).param_oids == [25, 23]
    assert run(session, sql, [b"001", b"001"]).rows == [(1,)]


@pytest.mark.parametrize("count", [0, 2, 3, 5])
def test_fetch_count(session, count):
    sql = "SELECT id FROM labels ORDER BY id OFFSET $1 ROWS FETCH FIRST $2 ROWS ONLY"
    result = run(session, sql, [b"0", str(count).encode()])
    assert result.rows == [(i + 1,) for i in range(min(count, 3))]
    assert bool(result.notices) == (count > 3)


@pytest.mark.parametrize("describe", [True, False])
@pytest.mark.parametrize("condition", ["id = 3", "id < 0", "id > 0"])
def test_result_types(session, describe, condition):
    sql = f"SELECT delta, slot, plain FROM spans WHERE {condition} ORDER BY id"
    stmt = session.prepare(sql, extended=True)
    fields = [("delta", 1186), ("slot", 1266), ("plain", 1083)]
    if describe:
        assert session.describe(stmt) == fields
    result = session.run(stmt, sql)
    assert result.fields == fields
    if condition == "id > 0":
        assert result.rows[2] == (None, None, None)
        for row, offset in zip(result.rows[:2], ["+05:45:17", "-03:30:17"], strict=True):
            assert pgtypes.text_value(row[1], 1266) == "12:34:56.123456" + offset
            with pytest.raises(pgtypes.UnsupportedBinary):
                pgtypes.binary_value(row[1], 1266)


@pytest.mark.parametrize("binary", [False, True])
def test_decimal_precision(session, binary):
    for i in (0, 1):
        value = decimal.Decimal(f"1.234567890123456789012345678912345678{i}e28")
        data = pgtypes.binary_value(value, 1700) if binary else f"1234567890123456789012345678912345678{i}e-9".encode()
        with decimal.localcontext() as ctx:
            ctx.prec = 12
            result = run(session, "SELECT id FROM money_cases WHERE amount = $1", [data], [1700], binary)
        assert result.rows == [(i + 1,)]


@pytest.mark.parametrize("binary", [False, True])
def test_mixed_scale_array(session, binary):
    amounts = [decimal.Decimal("9007199254740992.01"), decimal.Decimal("9223372036854775808")]
    data = pgtypes.binary_value(amounts, 1231) if binary else b"{9007199254740992.01,9223372036854775808}"
    result = run(session, "SELECT id FROM invoice WHERE amount = ANY($1) ORDER BY id", [data], [1231], binary)
    assert result.rows == [(2,), (4,)]


def test_session_zone(session):
    sql = "SELECT id FROM events WHERE posted_at = $1"
    stmt = session.prepare(sql, extended=True)
    assert stmt.param_oids == [1184]
    assert session.settings["timezone"] == "UTC"
    assert session.describe(stmt) == [("id", 23)]
    assert session.run(stmt, session.bind(stmt, [None], [0])).rows == []
    for zone, key in [(b"", 11), (b"+00:00", 11), (b"-08:00", 43)]:
        bound = session.bind(stmt, [b"2025-01-15 23:59:59.123456" + zone], [0])
        assert session.run(stmt, bound).rows == [(key,)]


@pytest.mark.parametrize("column,oid,width", [("d", 1082, 4), ("ts", 1114, 8)])
def test_binary_temporal_bind(session, column, oid, width):
    sql = f"SELECT id FROM periods WHERE {column} IS NOT DISTINCT FROM $1"
    bound = 1 << (width * 8 - 1)
    texts = [b"-infinity", b"1999-12-31", None, b"2000-01-02", b"infinity"]
    if oid == 1114:
        texts[1], texts[3] = b"1999-12-31 23:59:59.999999", b"2000-01-01 00:00:00.000001"
    for i, value in enumerate([-bound, -1, None, 1, bound - 1]):
        data = value.to_bytes(width, "big", signed=True) if value is not None else None
        assert run(session, sql, [texts[i]], [oid]).rows == [(i + 1,)]
        assert run(session, sql, [data], [oid], True).rows == [(i + 1,)]
    with pytest.raises(PgError) as err:
        run(session, sql, [b"\x00"], [oid], True)
    assert err.value.code == "22P02"


@pytest.mark.parametrize("oid,element,width", [(1182, 1082, 4), (1115, 1114, 8)])
def test_temporal_array_bind(session, oid, element, width):
    value = (-(1 << (8 * width - 1))).to_bytes(width, "big", signed=True)
    header = struct.pack(">iiIii", 1, 0, element, 1, 1)
    stmt = session.prepare("SELECT $1", [oid], extended=True)
    assert "-infinity" in session.bind(stmt, [header + struct.pack(">i", width) + value], [1])
    with pytest.raises(PgError) as err:
        session.bind(stmt, [header + struct.pack(">i", width + 1) + value], [1])
    assert err.value.code == "22P02"


def test_numeric_bounds_and_adjacent_cents(session):
    sql = "SELECT id FROM invoice WHERE amount = $1"
    for amount in (b"1e1000", b"1e-1000"):
        with pytest.raises(PgError) as error:
            run(session, sql, [amount], [1700])
        assert error.value.code == "22P02"
    for cents in (1, 2):
        query = "SELECT CAST(70368744177664.01 AS DECIMAL(18,2)) = $1"
        assert run(session, query, [f"703687441776640{cents}e-2".encode()], [1700]).rows == [(cents == 1,)]


def test_whole_minute_offsets():
    for seconds, suffix in [(0, "+00"), (20700, "+05:45"), (-10807, "-03:00:07")]:
        time = datetime.time(1, 2, 3, tzinfo=datetime.timezone(datetime.timedelta(seconds=seconds)))
        assert pgtypes.text_value(time, 1266) == "01:02:03" + suffix


def test_protocol_reuse_and_binary_results(session):
    """Use libpq to send actual Parse, Describe, Bind and Execute messages."""
    from test_pg_endpoint import serve
    from psycopg import generators
    from psycopg.pq import ExecStatus

    endpoint = serve(session.gateway)
    try:
        with endpoint.connect() as connection:
            client = connection.pgconn
            def send(method, *args):
                # Non-blocking libpq calls let the local server thread run.
                method(*args)
                result, = connection.wait(generators.execute(client))
                return result

            sql = b"SELECT id FROM periods WHERE d = $1"
            assert send(client.send_prepare, b"by_date", sql, [1082]).status == ExecStatus.COMMAND_OK
            assert send(client.send_describe_prepared, b"by_date").ftype(0) == 23
            for wire_value, expected in [(-2147483648, b"1"), (-1, b"2"), (1, b"4"), (2147483647, b"5")]:
                result = send(client.send_query_prepared, b"by_date", [struct.pack(">i", wire_value)], [1])
                assert result.status == ExecStatus.TUPLES_OK
                assert result.ntuples == 1 and result.get_value(0, 0) == expected
            page = send(client.send_query_params,
                b"SELECT id FROM periods ORDER BY id OFFSET $1 ROWS FETCH FIRST $2 ROWS ONLY",
                [b"2", b"2"], [0, 0],
            )
            assert [page.get_value(i, 0) for i in range(page.ntuples)] == [b"3", b"4"]
            result = send(client.send_query_params, b"SELECT slot FROM spans WHERE id = 1", [])
            assert result.ftype(0) == 1266 and result.get_value(0, 0) == b"12:34:56.123456+05:45:17"
    finally:
        endpoint.server.close()


@pytest.mark.parametrize("wire", [b"1e-38", b"2e-38"])
def test_last_fractional_digit_is_exact(session, wire):
    sql = "SELECT CAST('0.00000000000000000000000000000000000001' AS DECIMAL(38,38)) = $1"
    assert run(session, sql, [wire], [1700]).rows == [(wire == b"1e-38",)]
    stmt = session.prepare("SELECT $1 AS amount", [1700], extended=True)
    result = session.run(stmt, session.bind(stmt, [wire], [0]))
    assert result.fields == [("amount", 1700)]
    assert result.rows == [(decimal.Decimal(wire.decode()),)]
