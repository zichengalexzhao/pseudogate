from contextlib import closing

import duckdb
from conftest import TEST_KEY, table_rows

from pseudogate.backends import DuckDBBackend
from pseudogate.demo import build_demo_duckdb
from pseudogate.gateway import Gateway
from pseudogate.groups import Rule
from pseudogate.tokens import TokenKey


def test_default_group_minimum_counts_49_and_50_people_not_orders(tmp_path):
    """Intent: the default withholds 49 distinct shoppers and accepts exactly 50, even with repeat orders."""
    path = build_demo_duckdb(tmp_path / "shop.duckdb")
    with duckdb.connect(str(path)) as database:
        database.execute("""
            INSERT INTO customers (id, full_name, email)
            SELECT id, 'Demo Shopper ' || id, 'shopper' || id || '@example.com'
            FROM range(41, 51) AS shoppers(id)
        """)
        # Both dates have 51 orders; orders beyond each day's shopper count repeat its last shopper.
        database.execute("""
            INSERT INTO orders (id, customer_id, ordered_on, total, status)
            SELECT first_id + n, least(n, people), ordered_on, 24.00, 'delivered'
            FROM (VALUES (2000, 49, DATE '2026-01-10'), (2100, 50, DATE '2026-01-11'))
                AS days(first_id, people, ordered_on)
            CROSS JOIN range(1, 52) AS order_numbers(n)
        """)

    with closing(DuckDBBackend(str(path))) as backend:
        gateway = Gateway(
            backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()),
            groups_only={"main.orders": Rule("customer_id")},
        )
        reply = gateway.run_query("""
            SELECT ordered_on, count(*) AS orders FROM orders
            WHERE ordered_on BETWEEN DATE '2026-01-10' AND DATE '2026-01-11'
            GROUP BY ordered_on ORDER BY ordered_on
        """)

    assert table_rows(reply) == [["2026-01-11", "51"]]
