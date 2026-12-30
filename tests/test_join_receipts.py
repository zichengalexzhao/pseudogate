import pytest

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.rewrite import rewrite


def _read(sql, **kwargs):
    tables = [Table("public", name, [Column(c, "integer") for c in names])
              for name, names in (("customers", ["id", "region"]), ("orders", ["id", "customer_id", "total"]))]
    return rewrite(sql, Catalog("postgres", tables, ["public"]), max_rows=5, **kwargs)


JOIN = " FROM customers c JOIN orders o ON c.id = o.customer_id"


def test_join_observation_preserves_case_and_ignores_unread_duplicates():
    sql = ('SELECT "C".region, SUM(o.total) AS sales FROM customers "C" LEFT JOIN orders o '
           'ON "C".id = o.customer_id GROUP BY "C".region ORDER BY sales')
    observed = _read(sql, observe_access=True)
    assert [(t.name, c.name) for t, c in observed.observed_columns] == [
        ("customers", "id"), ("customers", "region"), ("orders", "customer_id"), ("orders", "total"),
    ]
    plain = _read(sql)
    assert plain.sql == observed.sql and plain.observed_columns is None


@pytest.mark.parametrize("sql", [
    "SELECT region" + JOIN,
    "SELECT c.*" + JOIN,
    "SELECT c" + JOIN,
    "SELECT c.id FROM customers c JOIN orders o USING (id)",
    "SELECT c.id FROM customers c NATURAL JOIN orders o",
    "SELECT c.id FROM customers c JOIN customers d ON c.id = d.id",
    "SELECT c.id FROM customers c JOIN (SELECT customer_id FROM orders) o ON c.id = o.customer_id",
    "SELECT c.id" + JOIN + " WHERE EXISTS (SELECT 1)",
    "SELECT c.id AS total" + JOIN + " ORDER BY total",
    "SELECT c.id AS x, o.total AS x" + JOIN,
    "SELECT c.id" + JOIN + " JOIN orders p ON c.id = p.customer_id",
])
def test_unresolved_join_reports_no_observation(sql):
    assert _read(sql, observe_access=True).observed_columns is None
