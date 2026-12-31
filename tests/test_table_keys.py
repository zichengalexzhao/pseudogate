"""A single describe_table reply should give usable keys without a full schema call."""

import anyio
import pytest
from mcp import Client

from pseudogate.backends import Result
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.editor import EditorGateway
from pseudogate.gateway import Gateway, _table_keys
from pseudogate.server import COMPACT_SCHEMA_COLUMNS, build_server
from pseudogate.tokens import TokenKey


def shop():
    parent = Table("main", "customers", [Column("id", "INTEGER", primary=True)])
    child = Table("main", "orders", [
        Column("customer_id", "INTEGER", primary=True, references=("main", "customers", "id")),
        Column("sequence", "INTEGER", primary=True),
    ])
    return Catalog("duckdb", [parent, child], ["main"])


def test_one_protected_read_returns_both_keys(monkeypatch):
    calls = []
    gateway = Gateway(None, shop(), TokenKey(b"k" * 32))

    def sample(sql, tool, *, entry):
        calls.append(tool)
        return Result(["customer_id", "sequence"], [], False)

    monkeypatch.setattr(gateway, "_run", sample)
    text = gateway.describe_table("orders")
    assert calls == ["describe_table"]
    assert "Primary key columns: customer_id, sequence" in text
    assert "Foreign key columns: customer_id -> main.customers.id" in text
    assert "Sample rows" in text


def test_reload_during_sample_omits_stale_keys(monkeypatch):
    gateway = Gateway(None, shop(), TokenKey(b"k" * 32))

    def reload(sql, tool, *, entry):
        gateway.catalog = shop()
        gateway.catalog.tables[0].columns[0].hidden = "name"
        return Result(["sequence"], [], False)

    monkeypatch.setattr(gateway, "_run", reload)
    assert "Foreign key columns" not in gateway.describe_table("orders")


def test_mcp_and_editor_see_the_same_local_keys(monkeypatch):
    gateway = Gateway(None, shop(), TokenKey(b"k" * 32))
    monkeypatch.setattr(gateway, "_run", lambda *a, **kw: Result(["sequence"], [], False))

    async def describe():
        async with Client(build_server(gateway)) as client:
            return await client.call_tool("describe_table", {"table": "orders"})

    result = anyio.run(describe)
    assert not result.is_error
    text = result.content[0].text
    assert "customer_id -> main.customers.id" in text
    assert result.structured_content["result"] == text
    assert EditorGateway(gateway).describe_table("orders") == {"ok": True, "text": text}


@pytest.mark.parametrize("side", ["parent", "child"])
@pytest.mark.parametrize("rule", ["hidden", "removed", "withheld"])
def test_unavailable_columns_are_not_recommended(side, rule):
    catalog = shop()
    parent, child = catalog.tables
    column = (parent if side == "parent" else child).columns[0]
    if rule == "hidden":
        column.hidden = "name"
    else:
        column.change = rule
    text = _table_keys(child, catalog)
    assert "Foreign key" not in text
    assert ("Primary key" in text) == (side == "parent")


def test_unserved_reference_is_omitted():
    child = shop().tables[1]
    assert _table_keys(child, Catalog("duckdb", [child], ["main"])) == "Primary key columns: customer_id, sequence"


def test_quoted_names_keep_dotted_components_distinct():
    parent = Table("sales.archive", 'a"b', [Column("item.id", "INTEGER")])
    child = Table("main", "orders", [Column("item", "INTEGER", references=(parent.schema, parent.name, "item.id"))])
    catalog = Catalog("postgres", [parent, child], ["main"])
    assert _table_keys(child, catalog) == 'Foreign key columns: item -> "sales.archive"."a""b"."item.id"'


def test_lookup_size_is_independent_of_unrelated_tables(monkeypatch):
    def replies(count):
        catalog = shop()
        extra = [
            Table("main", f"orders_archive_{i}", [Column(f"metric_{n}", "INTEGER") for n in range(20)])
            for i in range(count)
        ]
        gateway = Gateway(None, Catalog("duckdb", catalog.tables + extra, ["main"]), TokenKey(b"k" * 32))
        monkeypatch.setattr(gateway, "_run", lambda *a, **kw: Result(["customer_id", "sequence"], [(3, 1)], False))
        return gateway.describe_table("orders"), gateway.list_tables(), gateway.schema()

    small, _, _ = replies(0)
    local, listing, full = replies(100)
    assert local == small
    assert "customer_id -> main.customers.id" in local
    assert "customer_id integer pk fk:main.customers.id" in full
    assert len(listing) + len(local) < len(full)
    print(f"102 tables, reply characters: describe_table={len(local)}, list_tables={len(listing)}, schema={len(full)}")


@pytest.mark.parametrize("extra, first", [(0, "schema"), (1, "schema(search=")])
def test_discovery_hint_uses_catalog_width_without_reading_rows(extra, first):
    columns = [Column(f"field_{i}", "INTEGER") for i in range(COMPACT_SCHEMA_COLUMNS + extra)]
    catalog = Catalog("postgres", [Table("main", "orders", columns)], ["main"])
    gateway = Gateway(None, catalog, TokenKey(b"k" * 32))
    assert f"Start with {first}" in build_server(gateway).instructions
    assert columns[-1].name in gateway.schema()


def test_mixed_case_duckdb_reference_uses_catalog_folding():
    from pseudogate.gateway import _table_keys

    target = Table("Main", "Customer", [Column("ID", "INTEGER")])
    orders = Table("Main", "Orders", [Column("ref", "INTEGER", references=("Main", "Customer", "ID"))])
    catalog = Catalog("duckdb", [orders, target], ["Main"])
    assert "ref -> Main.Customer.ID" in _table_keys(orders, catalog)
    assert Catalog("postgres", [target], ["Main"]).find_exact(("main", "customer")) is None


def test_schema_search_matches_declared_keys_without_reads(monkeypatch):
    catalog = shop()
    parent, child = catalog.tables
    parent.columns.append(Column("email", "VARCHAR", kind="EMAIL", description="private note"))
    child.description = "internal note"
    extra = [Table("main", f"archive_{i}", [Column(f"metric_{n}", "INTEGER") for n in range(20)])
             for i in range(100)]
    gateway = Gateway(None, Catalog("duckdb", catalog.tables + extra, ["main"]), TokenKey(b"k" * 32))
    full = gateway.schema()
    monkeypatch.setattr(gateway, "_hints", lambda *a: pytest.fail("read value hints"))

    async def check():
        async with Client(build_server(gateway)) as client:
            result = await client.call_tool("schema", {"search": "CUSTOMER"})
            assert not result.is_error
            text = result.content[0].text
            assert result.structured_content["result"] == text
            assert EditorGateway(gateway).schema(search="CUSTOMER") == {"ok": True, "text": text}
            assert "main.customers(" in text and "main.orders(" in text
            assert "customer_id -> main.customers.id" in text and "email varchar token:EMAIL" in text
            assert "archive" not in text and "note" not in text and "Sample rows" not in text
            assert len(text) < len(full) / 10
            pair = gateway.schema(["orders", "customer"])
            assert pair.count("main.orders(") == pair.count("main.customers(") == 1
            assert "customer_id -> main.customers.id" in pair and "archive" not in pair
            assert "note" not in pair and "Sample rows" not in pair
            print(f"102 tables, reply characters: schema={len(full)}, search={len(text)}")
            assert (await client.call_tool("schema", {"offset": 1})).is_error

    anyio.run(check)


def test_search_pages_are_stable_and_wide_tables_are_marked():
    tables = [Table("main", f"orders_{i}", [Column(f"field_{n}", "INTEGER") for n in range(11)])
              for i in range(10)]
    gateway = Gateway(None, Catalog("duckdb", tables[::-1], ["main"]), TokenKey(b"k" * 32))
    first = gateway.schema("orders")
    last = gateway.schema("orders", 8)
    assert "offset=8" in first and "field_10" not in first and "1 more" in first
    assert "offset=" not in last
    for i in range(10):
        assert (f"main.orders_{i}(" in first) == (i < 8)
        assert (f"main.orders_{i}(" in last) == (i >= 8)
    assert gateway.schema(["orders", "ORDERS", "field_1"]) == first
    assert gateway.schema(["field_1", "orders"], 8) == last
    assert "No more matches" in gateway.schema("orders", 10)
    for terms in ([], ["orders", " "], ["orders", 1], ["x"] * 5, ["x" * 129]):
        assert not EditorGateway(gateway).schema(search=terms)["ok"]
    assert "No matching" in gateway.schema(".*")
    assert "No matching" in gateway.schema("unseen") and "unseen" not in gateway.schema("unseen")
    for args in [("   ",), ("x" * 129,), ("orders", -1), ("orders", True)]:
        assert not EditorGateway(gateway).schema(*args)["ok"]


@pytest.mark.parametrize("rule", ["hidden", "removed", "withheld"])
def test_search_excludes_unavailable_columns_and_partial_keys(rule):
    catalog = shop()
    gateway = Gateway(None, catalog, TokenKey(b"k" * 32))
    parent, child = catalog.tables
    parent.columns[0].hidden = "name"
    assert "main.customers" not in gateway.schema("orders")
    if rule == "hidden":
        child.columns[0].hidden = "name"
    else:
        child.columns[0].change = rule
    assert "No matching" in gateway.schema("customer")
    text = gateway.schema("orders")
    assert "customer_id" not in text and "Primary key" not in text and "Foreign key" not in text
