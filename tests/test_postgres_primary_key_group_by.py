"""Check the grouping that Postgres will see, without opening a database."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.catalog import Catalog, Column, Table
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
], ids=["single-table", "joined-aggregate"])
@pytest.mark.parametrize("group_by", ["p.id", 'p.id, p."First Stocked"'],
                         ids=["primary-key-only", "explicit-grouping-control"])
def test_postgres_groups_columns_served_through_projection(catalog, selection, group_by):
    query = f"{selection} GROUP BY {group_by}"
    direct = sqlglot.parse_one(query, read="postgres")
    rewritten = rewrite(query, catalog, max_rows=100).sql
    outer = sqlglot.parse_one(rewritten, read="postgres")

    products = outer.args["from_"].this
    assert isinstance(products, exp.Subquery)
    assert products.alias == "p"
    assert outer.expressions == direct.expressions

    # Postgres cannot use a base-table primary key to validate grouping at the derived-table level.
    grouped = {(column.table, column.name) for column in outer.args["group"].expressions
               if isinstance(column, exp.Column)}
    assert {("p", "id"), ("p", "First Stocked")} <= grouped, rewritten
