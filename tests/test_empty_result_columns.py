from conftest import TEST_KEY

from pseudogate.backends import DuckDBBackend
from pseudogate.rewrite import Rewritten
from pseudogate.tokens import TokenKey


def test_duckdb_keeps_aliases_in_select_order_when_no_rows_match(demo_duckdb):
    # serve-pg needs the backend's column metadata even when a query returns no rows.
    query = Rewritten(
        sql="SELECT status AS order_status, id AS order_id FROM orders WHERE id = -1",
        tables=[],
        uses_key=False,
    )
    backend = DuckDBBackend(str(demo_duckdb))
    try:
        result = backend.execute(query, TokenKey(TEST_KEY.encode()), max_rows=10)
    finally:
        backend.close()

    assert result.rows == []
    assert result.columns == ["order_status", "order_id"]
    assert result.types == ["VARCHAR", "INTEGER"]
