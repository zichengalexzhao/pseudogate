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


@pytest.mark.parametrize("schemas", ['a, "a.b"', '"a.b", a'])
def test_ambiguous_label_requires_exact_choice_before_sampling(tmp_path, monkeypatch, schemas):
    import anyio
    from mcp import Client
    from pseudogate.server import build_server

    db = tmp_path / "labels.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute('CREATE SCHEMA a')
        con.execute('CREATE SCHEMA "a.b"')
        con.execute("""CREATE TABLE a."b.c" AS SELECT 22 AS from_table_dot, 'east' AS region""")
        con.execute("""CREATE TABLE "a.b".c AS SELECT 11 AS from_schema_dot, 'west' AS region""")
    config = tmp_path / "pseudogate.yaml"
    config.write_text(f"schemas: [{schemas}]\ndetect: names\nvalue_hints: true\nrefresh_minutes: 0\n")
    gateway = open_gateway("duckdb", str(db), "--config", str(config), monkeypatch=monkeypatch)

    async def check():
        async with Client(build_server(gateway)) as client:
            listing = (await client.call_tool("list_tables", {})).content[0].text
            schema = (await client.call_tool("schema", {})).content[0].text
            with monkeypatch.context() as patch:
                patch.setattr(gateway.backend, "execute", lambda *a, **kw: pytest.fail("sampled ambiguous table"))
                refusal = await client.call_tool("describe_table", {"table": "a.b.c"})
                assert refusal.is_error and "ambiguous" in refusal.content[0].text
            for label, bare, value in [('"a"."b.c"', "b.c", "22"), ('"a.b"."c"', "c", "11")]:
                assert label in listing and label in schema and label in refusal.content[0].text
                for choice in (label, bare):
                    reply = await client.call_tool("describe_table", {"table": choice})
                    assert not reply.is_error
                    region = "east" if value == "22" else "west"
                    assert table_rows(reply.content[0].text.partition("\n\n")[2]) == [[value, region]]
                    line = next(line for line in schema.splitlines() if line.startswith(label + "("))
                    assert f"values:{region}" in line

    try:
        anyio.run(check)
    finally:
        gateway.backend.close()
