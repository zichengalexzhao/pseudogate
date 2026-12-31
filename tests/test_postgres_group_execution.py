"""Exercise the served Postgres GROUP BY query and its dependency probes."""

from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from conftest import POSTGRES_DSN, READER_ROLE, TEST_KEY

from pseudogate import backends
from pseudogate.backends import PostgresBackend
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.tokens import TokenKey

SCHEMA = "pk_group_repro"
FIXTURE = Path(__file__).parent / "fixtures" / "postgres_primary_key_group_by.sql"
JOIN = ('SELECT p.id, p."First Stocked", SUM(m.quantity) AS units '
        'FROM pk_group_repro.products AS p JOIN pk_group_repro.stock_moves AS m ON m.product_id = p.id '
        'GROUP BY p.id')
EXPECTED = [(1, date(2030, 1, 2), 5), (2, date(2030, 1, 2), 7), (3, None, 11)]


@pytest.fixture
def stockroom(postgres_demo):
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as admin, closing(PostgresBackend(postgres_demo)) as backend:
        admin.execute(FIXTURE.read_text(encoding="utf-8"))
        try:
            admin.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {READER_ROLE}")
            admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO {READER_ROLE}")
            yield admin, backend
        finally:
            admin.execute(f"DROP SCHEMA {SCHEMA} CASCADE")


def _gateway(backend, **kwargs):
    catalog = backend.load_catalog([SCHEMA])
    backend.load_keys(catalog)
    return Gateway(backend, catalog, TokenKey(TEST_KEY.encode()), **kwargs)


@pytest.mark.parametrize("control", ["key-only", "explicit", "rejected-probe"])
def test_gateway_results_match_postgres(postgres_demo, stockroom, control):
    admin, backend = stockroom
    query = JOIN
    if control != "key-only":
        admin.execute('''CREATE TABLE pk_group_repro.deferred_products (
                             id INTEGER PRIMARY KEY DEFERRABLE, "First Stocked" DATE);
                         INSERT INTO pk_group_repro.deferred_products SELECT * FROM pk_group_repro.products''')
        admin.execute(f"GRANT SELECT ON pk_group_repro.deferred_products TO {READER_ROLE}")
        query = query.replace("pk_group_repro.products AS p", "pk_group_repro.deferred_products AS p")
        query += ', "First Stocked"'
        if control == "rejected-probe":
            query = query.replace("JOIN pk_group_repro.stock_moves AS m",
                                  "JOIN (SELECT product_id, quantity FROM pk_group_repro.stock_moves) AS m")
    query += " ORDER BY p.id"
    with psycopg.connect(postgres_demo, options="-c DateStyle=ISO") as direct:
        assert direct.execute(query).fetchall() == EXPECTED
    result = _gateway(backend).query(query, "test_grouping")
    assert result.columns == ["id", "First Stocked", "units"]
    assert result.rows == EXPECTED


def _add_child(admin):
    admin.execute("SET lock_timeout = '2s'")
    admin.execute('''CREATE TABLE pk_group_repro.new_child () INHERITS (pk_group_repro.products);
                     INSERT INTO pk_group_repro.new_child VALUES (1, DATE '2031-01-02')''')


def test_ordinary_parent_does_not_read_a_child_attached_after_the_probe(stockroom, monkeypatch):
    admin, backend = stockroom
    confirm = backends.confirm_group_key

    def attach_child(cursor, table, keys, dependent):
        kind = confirm(cursor, table, keys, dependent)
        _add_child(admin)
        return kind

    monkeypatch.setattr(backends, "confirm_group_key", attach_child)
    assert _gateway(backend).query(JOIN + " ORDER BY p.id", "test_grouping").rows == EXPECTED


def test_grouping_does_not_change_a_table_with_an_existing_child(stockroom):
    admin, backend = stockroom
    _add_child(admin)
    gateway = _gateway(backend)
    with pytest.raises(GatewayError) as failure:
        gateway.query(JOIN, "test_grouping")
    assert failure.value.sqlstate == "42803"
    result = gateway.query(JOIN + ', p."First Stocked" ORDER BY p.id, p."First Stocked"', "test_grouping")
    assert result.rows == [EXPECTED[0], (1, date(2031, 1, 2), 5), *EXPECTED[1:]]


def test_partitioned_parent_still_reads_its_partitions(stockroom):
    admin, backend = stockroom
    admin.execute('''CREATE TABLE pk_group_repro.partitioned_products (id INTEGER PRIMARY KEY, "First Stocked" DATE)
                         PARTITION BY RANGE (id);
                     CREATE TABLE pk_group_repro.inventory_partition PARTITION OF pk_group_repro.partitioned_products
                         FOR VALUES FROM (1) TO (10);
                     INSERT INTO pk_group_repro.partitioned_products SELECT * FROM pk_group_repro.products''')
    admin.execute(f"GRANT SELECT ON pk_group_repro.partitioned_products TO {READER_ROLE}")
    query = JOIN.replace("pk_group_repro.products AS p", "pk_group_repro.partitioned_products AS p")
    assert _gateway(backend).query(query + " ORDER BY p.id", "test_grouping").rows == EXPECTED


@pytest.mark.parametrize("advance", [1, 3], ids=["decreasing", "exhausted"])
def test_group_probes_and_select_spend_one_timeout(stockroom, monkeypatch, advance):
    _, backend = stockroom
    backend.timeout = 5
    clock = 0
    observed = []
    confirm = backends.confirm_group_key

    def record_budget(cursor, table, keys, dependent):
        nonlocal clock
        observed.append(cursor.execute("SELECT current_setting('statement_timeout')").fetchone()[0])
        clock += advance
        return confirm(cursor, table, keys, dependent)

    monkeypatch.setattr(backends, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(backends, "confirm_group_key", record_budget)
    query = '''SELECT p.id, p."First Stocked", q."First Stocked", current_setting('statement_timeout') AS budget
               FROM pk_group_repro.products p JOIN pk_group_repro.products q ON p.id = q.id
               GROUP BY p.id, q.id ORDER BY p.id'''
    gateway = _gateway(backend, allow_functions=frozenset({"current_setting"}))
    if advance == 1:
        assert [row[-1] for row in gateway.query(query, "test_grouping").rows] == ["3s"] * 3
    else:
        with pytest.raises(GatewayError) as failure:
            gateway.query(query, "test_grouping")
        assert failure.value.sqlstate == "57014"
        assert gateway.query("SELECT 1", "test_grouping").rows == [(1,)]
    assert observed == ["5s", f"{5 - advance}s"]
