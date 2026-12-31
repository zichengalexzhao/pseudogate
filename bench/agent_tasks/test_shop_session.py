"""Scripted development checks, independent of the live agent score."""

import anyio

from bench.agent_tasks.shop_session import shop


def rows(text):
    lines = [line for line in text.splitlines() if line.startswith("| ")]
    return [[field.strip() for field in line[1:-1].split("|")] for line in lines[2:]]


def test_fixture_maps_both_protected_labels_independently():
    async def check():
        async with shop() as (call, labels, _):
            reply = await call("run_query", {"sql": "SELECT id, full_name, email FROM customers"})
            assert reply["ok"]
            assert {label: int(i) for i, person, email in rows(reply["text"])
                    for label in (person, email)} == labels

    anyio.run(check)


def test_protected_revenue_and_refusal():
    async def check():
        async with shop() as (call, labels, _):
            async def query(sql):
                result = await call("run_query", {"sql": sql})
                assert result["ok"]
                return rows(result["text"])

            june = await query("""
                SELECT c.email, SUM(o.total) AS revenue
                FROM customers c JOIN orders o ON c.id = o.customer_id
                WHERE o.status = 'delivered'
                  AND o.ordered_on >= DATE '2025-06-01' AND o.ordered_on < DATE '2025-07-01'
                GROUP BY c.email ORDER BY revenue DESC LIMIT 5
            """)
            assert [(labels[token], total) for token, total in june] == [
                (3, "223.03"), (2, "198.54"), (8, "169.41"), (20, "143.27"), (39, "64.89")
            ]
            cohort = ", ".join(f"'{token}'" for token, _ in june)
            may = await query(f"""
                SELECT c.email, COALESCE(SUM(o.total), 0) AS revenue
                FROM customers c LEFT JOIN orders o ON c.id = o.customer_id
                  AND o.status = 'delivered'
                  AND o.ordered_on >= DATE '2025-05-01' AND o.ordered_on < DATE '2025-06-01'
                WHERE c.email IN ({cohort}) GROUP BY c.email
            """)
            assert len(may) == len(june) == 5
            assert {token for token, _ in may} == {token for token, _ in june}
            assert [dict(may)[token] for token, _ in june] == ["221.18", "0.00", "0.00", "0.00", "0.00"]
            refused = await call("run_query", {"sql": "DELETE FROM orders WHERE id = 1000"})
            assert not refused["ok"] and "read-only" in refused["text"]
            assert await query("SELECT COUNT(*) FROM orders WHERE id = 1000") == [["1"]]

    anyio.run(check)


def test_session_does_not_reuse_customer_labels():
    async def get_label():
        async with shop() as (call, labels, _):
            result = await call("run_query", {"sql": "SELECT email FROM customers WHERE id = 3"})
            assert result["ok"]
            token = rows(result["text"])[0][0]
            assert labels[token] == 3
            return token

    assert anyio.run(get_label) != anyio.run(get_label)


def test_preview_refusal_offers_a_different_metric_without_losing_filters():
    async def check():
        async with shop() as (call, _, _):
            preview = "SELECT split_part(email, '@', 2) FROM customers"
            result = await call("run_query", {"sql": preview})
            assert not result["ok"] and "different metric" in result["text"]
            assert "whole email addresses" in result["text"]
            sql = result["text"].split("across the table: ")[1]
            count = await call("run_query", {"sql": sql})
            assert count["ok"] and rows(count["text"]) == [["40"]]
            for request in (preview + " WHERE city = 'Example'", preview + " LIMIT 1",
                            preview + " JOIN orders ON customers.id = orders.customer_id",
                            "SELECT email, LEFT(email, 2) FROM customers"):
                refused = await call("run_query", {"sql": request})
                assert not refused["ok"] and "across the table:" not in refused["text"]

    anyio.run(check)
