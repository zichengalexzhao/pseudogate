"""Check the grouping that Postgres will see, without opening a database."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.pg_grouping import group_additions, with_group_additions
from pseudogate.rewrite import rewrite


@pytest.fixture
def catalog():
    schema = "pk_group_repro"
    return Catalog("postgres", [
        Table(schema, "products", [
            Column("id", "INTEGER", key=True, primary=True),
            Column("First Stocked", "DATE"),
        ]),
        Table(schema, "stock_moves", [
            Column("product_id", "INTEGER", key=True, references=(schema, "products", "id")),
            Column("quantity", "INTEGER"),
        ]),
    ], [schema])


@pytest.mark.parametrize("selection", [
    'SELECT p.id, p."First Stocked" FROM pk_group_repro.products AS p',
    'SELECT p.id, p."First Stocked", SUM(m.quantity) AS units '
    'FROM pk_group_repro.products AS p '
    'JOIN pk_group_repro.stock_moves AS m ON m.product_id = p.id',
    'SELECT p.id, "First Stocked", SUM(m.quantity) AS units '
    'FROM pk_group_repro.products AS p '
    'JOIN pk_group_repro.stock_moves AS m ON m.product_id = p.id',
], ids=["single-table", "joined-aggregate", "unqualified-output"])
@pytest.mark.parametrize("group_by", ["p.id", 'p.id, "First Stocked"'],
                         ids=["primary-key-only", "explicit-grouping-control"])
def test_postgres_groups_columns_served_through_projection(catalog, selection, group_by):
    query = f"{selection} GROUP BY {group_by}"
    direct = sqlglot.parse_one(query, read="postgres")
    rewritten = rewrite(query, catalog, max_rows=100)
    checks = []

    def confirm(table, keys, dependent):
        checks.append((table.name, keys, dependent))
        return "r"

    additions = group_additions(rewritten.sql, rewritten.tables, confirm)
    if group_by == "p.id":
        assert checks == [("products", ["id"], "First Stocked")]
    else:
        assert not checks and not additions
    sql = with_group_additions(rewritten.sql, additions)
    outer = sqlglot.parse_one(sql, read="postgres")

    products = outer.args["from_"].this
    assert isinstance(products, exp.Subquery)
    assert products.alias == "p"
    assert outer.expressions == direct.expressions
    assert bool(products.this.args["from_"].this.args.get("only")) == (group_by == "p.id")

    # Postgres cannot use a base-table primary key to validate grouping at the derived-table level.
    grouped = {(column.table, column.name) for column in outer.args["group"].expressions
               if isinstance(column, exp.Column)}
    grouped = {(owner or "p", name) for owner, name in grouped}
    assert {("p", "id"), ("p", "First Stocked")} <= grouped, sql


@pytest.mark.parametrize("group_by", ['id, "Batch"', '1, 2'], ids=["named", "ordinal"])
def test_unqualified_complete_composite_key(catalog, group_by):
    catalog.tables[0].columns.append(Column("Batch", "INTEGER", key=True, primary=True))
    query = f'''SELECT id, "Batch", "First Stocked"
                FROM pk_group_repro.products AS "Stock" GROUP BY {group_by}'''
    rewritten = rewrite(query, catalog, max_rows=100)
    additions = group_additions(rewritten.sql, rewritten.tables, lambda *_: "p")
    outer = sqlglot.parse_one(with_group_additions(rewritten.sql, additions), read="postgres")
    *_, column = outer.args["group"].expressions
    assert (column.table, column.name) == ("Stock", "First Stocked")
    assert column.args["table"].quoted
    assert not outer.args["from_"].this.this.args["from_"].this.args.get("only")


@pytest.mark.parametrize("query, key_change", [
    ('SELECT id, "First Stocked" FROM pk_group_repro.products GROUP BY id', 'composite'),
    ('SELECT id, "First Stocked" FROM pk_group_repro.products GROUP BY id', 'token'),
    ('SELECT product_id, quantity FROM pk_group_repro.stock_moves GROUP BY product_id', None),
    ('SELECT id, "First Stocked" FROM pk_group_repro.products GROUP BY id, GROUPING SETS (())', None),
    ('SELECT p.id, p."First Stocked" FROM (SELECT id, "First Stocked" FROM pk_group_repro.products) p GROUP BY p.id', None),
], ids=["partial-key", "transformed-key", "foreign-key", "grouping-sets", "user-subquery"])
def test_unproven_dependency_does_not_expand(catalog, query, key_change):
    if key_change == "composite":
        catalog.tables[0].columns.append(Column("Batch", "INTEGER", key=True, primary=True))
    elif key_change == "token":
        catalog.tables[0].columns[0].kind = "ID"
    rewritten = rewrite(query, catalog, max_rows=100)

    def confirm(*_):
        pytest.fail("This query has no complete unchanged key to check")

    assert not group_additions(rewritten.sql, rewritten.tables, confirm)


def test_ambiguous_join_output_does_not_expand(catalog):
    catalog.tables[1].columns.append(Column("First Stocked", "DATE"))
    query = ('SELECT p.id, "First Stocked" FROM pk_group_repro.products AS p '
             'JOIN pk_group_repro.stock_moves AS m ON m.product_id = p.id GROUP BY p.id')
    rewritten = rewrite(query, catalog, max_rows=100)

    def confirm(*_):
        pytest.fail("An ambiguous name does not identify a dependent column")

    assert not group_additions(rewritten.sql, rewritten.tables, confirm)


def test_database_can_decline_the_expansion(catalog):
    query = 'SELECT id, "First Stocked" FROM pk_group_repro.products GROUP BY id'
    rewritten = rewrite(query, catalog, max_rows=100)
    checks = []

    def decline(table, keys, dependent):
        checks.append((table.name, keys, dependent))
        return None

    additions = group_additions(rewritten.sql, rewritten.tables, decline)
    assert checks == [("products", ["id"], "First Stocked")]
    assert with_group_additions(rewritten.sql, additions) == rewritten.sql
