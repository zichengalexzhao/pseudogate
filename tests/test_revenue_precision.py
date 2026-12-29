from decimal import Decimal

from conftest import POSTGRES_DSN, open_gateway


def test_gateway_preserves_postgres_order_totals_at_half_cent_boundaries(postgres_demo, monkeypatch):
    """Gateway text must match the cents stored in the demo shop's numeric(10,2) column."""
    import psycopg

    amounts = [
        ("12.004", "12.00"),
        ("12.005", "12.01"),
        ("12.006", "12.01"),
        ("-12.004", "-12.00"),
        ("-12.005", "-12.01"),
        ("-12.006", "-12.01"),
    ]
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as database:
        (last_order_id,) = database.execute("SELECT max(id) FROM orders").fetchone()
        orders = [
            (order_id, amount, expected)
            for order_id, (amount, expected) in enumerate(amounts, last_order_id + 1)
        ]
        selection = f"FROM orders WHERE id BETWEEN {orders[0][0]} AND {orders[-1][0]}"
        with database.transaction(), database.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO orders (id, customer_id, ordered_on, total, status) "
                "VALUES (%s, 7, DATE '2025-01-10', %s, 'delivered')",
                [(order_id, Decimal(amount)) for order_id, amount, _ in orders],
            )
        try:
            stored = database.execute(f"SELECT id, total::text {selection} ORDER BY id").fetchall()
            gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
            try:
                reply = gateway.run_query(f"SELECT id, total {selection} ORDER BY id")
            finally:
                gateway.backend.close()
        finally:
            database.execute(f"DELETE {selection}")

    print(f"PostgreSQL stored order totals: {stored}")
    print(f"Gateway protected result:\n{reply}")
    assert stored == [(order_id, expected) for order_id, _, expected in orders]
    assert reply == "\n".join([
        "| id | total |",
        "| --- | --- |",
        *(f"| {order_id} | {total} |" for order_id, total in stored),
        f"{len(orders)} rows.",
    ])
