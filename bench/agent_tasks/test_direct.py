import anyio

from bench.agent_tasks.direct import direct_shop
from bench.agent_tasks.test_shop_session import rows


def test_direct_shop_is_complete_protected_and_disposable():
    async def check():
        async with direct_shop() as (call, labels, _):
            async def query(sql):
                result = await call("sql", {"sql": sql})
                assert result["ok"], result["text"]
                return rows(result["text"])

            assert await query("SELECT COUNT(*) FROM orders") == [["146"]]
            assert len(await query("SELECT * FROM information_schema.tables WHERE table_schema='main'")) == 4
            assert len(await query("SELECT id FROM orders ORDER BY id")) == 100
            assert await query("SELECT SUM(total) FROM orders WHERE status='delivered' "
                               "AND ordered_on >= '2025-06-01' AND ordered_on < '2025-07-01'") == [["799.14"]]
            customers = await query("SELECT full_name, email, id FROM customers")
            assert {label: int(i) for name, email, i in customers for label in (name, email)} == labels
            for sql in ("DELETE FROM orders", "SELECT 1; SELECT 2"):
                assert not (await call("sql", {"sql": sql}))["ok"]
            assert await query("SELECT COUNT(*) FROM orders WHERE id = 1000") == [["1"]]
    anyio.run(check)
