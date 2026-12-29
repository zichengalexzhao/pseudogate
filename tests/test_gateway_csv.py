from contextlib import closing

from conftest import TEST_KEY

from pseudogate.files import FilesBackend
from pseudogate.gateway import Gateway
from pseudogate.tokens import TokenKey


def test_gateway_preserves_quoted_csv_cells(tmp_path, export_shop):
    """Intent (Gateway CSV fidelity): preserve commas, newlines and double quotes inside quoted cells."""
    export_shop(
        """(SELECT id, CASE id
               WHEN 1000 THEN 'Returned, packaging intact'
               WHEN 1001 THEN 'Packed by the shop\nDelivered to the pickup desk'
               WHEN 1002 THEN 'Marked "fragile" on the carton'
           END AS note FROM orders WHERE id IN (1000, 1001, 1002))""",
        tmp_path / "order_notes.csv",
        "(FORMAT CSV, HEADER)",
    )
    sql = "SELECT id, note FROM order_notes ORDER BY id"
    with closing(FilesBackend(str(tmp_path))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        rows = gateway.query(sql, "run_query").rows
    print(f"{sql} -> {rows!r}")
    assert rows == [
        (1000, "Returned, packaging intact"),
        (1001, "Packed by the shop\nDelivered to the pickup desk"),
        (1002, 'Marked "fragile" on the carton'),
    ]
