"""Regression: DuckDB discovery must preserve dots, spaces, and case in quoted names,
so a client can pass a listed table name to describe_table and sample the right table.
"""

from shutil import copyfile

import duckdb
import pytest
from conftest import open_gateway, table_rows

MAIN_REPORT = "main.Daily.Sales Report"
WEST_REPORT = "West.Shop.Daily.Sales Report"


@pytest.fixture
def shop_reports(demo_duckdb, tmp_path, monkeypatch):
    path = tmp_path / "shop.duckdb"
    copyfile(demo_duckdb, path)
    with duckdb.connect(str(path)) as con:
        con.execute('CREATE SCHEMA "West.Shop"')
        con.execute('''
            CREATE TABLE main."Daily.Sales Report" AS
            SELECT total AS "Order.Total" FROM orders WHERE id = 1001
        ''')
        con.execute('''
            CREATE TABLE "West.Shop"."Daily.Sales Report" AS
            SELECT total AS "Order.Total" FROM orders WHERE id = 1000
        ''')
    config = tmp_path / "pseudogate.yaml"
    config.write_text('schemas: [main, "West.Shop"]\n', encoding="utf-8")
    gateway = open_gateway("duckdb", str(path), "--config", str(config), monkeypatch=monkeypatch)
    try:
        yield gateway
    finally:
        gateway.backend.close()


def test_duckdb_discovery_preserves_quoted_names(shop_reports):
    listing = shop_reports.list_tables().splitlines()
    schema = shop_reports.schema().splitlines()

    for name in (MAIN_REPORT, WEST_REPORT):
        assert any(line.startswith(f"- {name} (") for line in listing)
        assert any(line.startswith(f"{name}(Order.Total ") for line in schema)


def test_duckdb_describe_samples_the_exact_listed_table(shop_reports):
    description, _, sample = shop_reports.describe_table(WEST_REPORT).partition("\n\n")

    assert table_rows(sample) == [["158.21"]]  # Order 1000's total in demo/shop.sql, not order 1001's.
    assert description.splitlines()[0] == WEST_REPORT
    assert [column[0] for column in table_rows(description)] == ["Order.Total"]
