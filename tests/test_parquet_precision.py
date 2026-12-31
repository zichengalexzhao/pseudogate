from contextlib import closing

from conftest import TEST_KEY, table_rows

from pseudogate.files import FilesBackend
from pseudogate.gateway import Gateway
from pseudogate.tokens import TokenKey


def test_parquet_decimal_preserves_exact_cents_and_null(tmp_path, export_shop):
    """Intent (Right answers): keep stored Parquet cents and nulls in the protected reply."""
    # At 2**47 dollars, binary64 rounds the two adjacent positive cent values to the same value.
    export_shop(
        """(
            SELECT id, CAST(CASE id
                WHEN 1000 THEN '140737488355328.03'
                WHEN 1001 THEN '140737488355328.04'
                WHEN 1002 THEN '-140737488355328.01'
            END AS DECIMAL(18, 2)) AS settlement_total
            FROM orders WHERE id IN (1000, 1001, 1002, 1003)
        )""",
        tmp_path / "settlements.parquet",
        "(FORMAT PARQUET)",
    )

    with closing(FilesBackend(str(tmp_path))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        reply = gateway.run_query("SELECT id, settlement_total FROM settlements ORDER BY id")

    assert table_rows(reply) == [
        ["1000", "140737488355328.03"],
        ["1001", "140737488355328.04"],
        ["1002", "-140737488355328.01"],
        ["1003", "NULL"],
    ]
    print(reply)
