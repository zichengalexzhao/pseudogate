"""The locked files backend in the approved files-backend roadmap part."""

from contextlib import closing

import duckdb
import pytest
from conftest import TEST_KEY, expected_token

from pseudogate.backends import DuckDBBackend
from pseudogate.detect import detect_columns
from pseudogate.files import FilesBackend
from pseudogate.freetext import Cleaner, PatternDetector
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.labels import Label
from pseudogate.tokens import TokenKey
from pseudogate.valuescan import ValueScan


def test_files_backend_serves_supported_direct_exports(tmp_path, export_shop):
    """Intent (files-backend): one DuckDB table per supported top-level file at startup."""
    export_shop("customers", tmp_path / "Customers.csv")
    export_shop("orders", tmp_path / "Orders.tsv", "(FORMAT CSV, DELIMITER '\t', HEADER)")
    export_shop("orders", tmp_path / "Order Totals.parquet")
    export_shop("customers", tmp_path / "Shop's Customers.json", "(FORMAT JSON, ARRAY true)")
    export_shop("customers", tmp_path / "Subscribers.jsonl", "(FORMAT JSON)")
    export_shop("customers", tmp_path / "People.ndjson", "(FORMAT JSON)")
    export_shop("customers", tmp_path / "backups" / "archive.csv")
    export_shop("customers", tmp_path / "customers.bak", "(FORMAT CSV)")

    with closing(FilesBackend(str(tmp_path))) as backend:
        export_shop("orders", tmp_path / "late.csv")
        catalog = backend.load_catalog([])
        assert catalog.dialect == "duckdb"
        assert {table.name for table in catalog.tables} == {
            "customers", "orders", "order_totals", "shop_s_customers", "subscribers", "people"
        }
        gateway = Gateway(backend, catalog, TokenKey(TEST_KEY.encode()))
        for table in ("customers", "shop_s_customers", "subscribers", "people"):
            sql = f"SELECT city FROM {table} WHERE id = 1"
            result = gateway.query(sql, "run_query").rows
            assert result == [("Lakeview",)]
            print(f"{sql} → {result}")
        for table in ("orders", "order_totals"):
            sql = f"SELECT status FROM {table} WHERE id = 1000"
            result = gateway.query(sql, "run_query").rows
            assert result == [("returned",)]
            print(f"{sql} → {result}")
        print("Catalog after adding a file:", [table.name for table in catalog.tables])


def test_files_backend_skips_unreadable_exports(tmp_path, export_shop, caplog):
    """Intent (files-backend): skip an unreadable export with one problem line and serve the rest."""
    good = export_shop("customers", tmp_path / "customers.csv")
    export_shop("orders", tmp_path / "orders.parquet", "(FORMAT CSV)")
    with closing(FilesBackend(str(tmp_path))) as backend:
        catalog = backend.load_catalog([])
        assert [table.name for table in catalog.tables] == ["customers"]
        rows = backend.hint_rows("SELECT count(*) FROM customers", 1)
        assert rows == [(40,)]
        assert backend.hint_rows("SELECT current_setting('allowed_paths')", 1) == [([str(good.resolve())],)]
    warnings = [r.getMessage() for r in caplog.records if r.name == "pseudogate"]
    assert len(warnings) == 1 and warnings[0].startswith("Skipping 'orders.parquet': DuckDB could not read it")
    print(warnings[0], "; customers count:", rows[0][0])


def test_files_backend_rejects_colliding_table_names(tmp_path, export_shop):
    """Intent (files-backend): two filenames mapping to the same table stop startup."""
    export_shop("customers", tmp_path / "Shop Customers.csv")
    export_shop("customers", tmp_path / "shop-customers.parquet")
    with pytest.raises(ValueError, match=r"'Shop Customers\.csv'.*'shop-customers\.parquet'.*'shop_customers'") as error:
        with closing(FilesBackend(str(tmp_path))):
            pass
    print(error.value)


def test_files_backend_locks_external_access_to_served_paths(tmp_path, export_shop):
    """Intent (files-backend): the DuckDB engine itself locks I/O to the served files."""
    folder = tmp_path / "served"
    good = export_shop("customers", folder / "customers.csv")
    unserved = export_shop("customers", folder / "customers.bak", "(FORMAT CSV)")
    outside = export_shop("customers", tmp_path / "outside.csv")
    (folder / "linked.csv").symlink_to(outside)
    output = folder / "export.csv"
    attachment = folder / "attached.duckdb"

    with closing(FilesBackend(str(folder))) as backend:
        conn = backend._con
        settings = conn.execute(
            "SELECT current_setting('allowed_paths'), current_setting('enable_external_access'), "
            "current_setting('lock_configuration')"
        ).fetchone()
        assert settings == ([str(good.resolve())], False, True)
        print("DuckDB", duckdb.__version__, "allows exactly customers.csv; external access off; settings locked")
        for label, sql in (
            ("unserved file", f"SELECT * FROM read_csv('{unserved.resolve()}')"),
            ("outside file", f"SELECT * FROM read_csv('{outside.resolve()}')"),
            ("COPY TO a new file", f"COPY customers TO '{output}'"),
            ("ATTACH a new database", f"ATTACH '{attachment}'"),
            ("INSTALL an extension", "INSTALL httpfs"),
        ):
            with pytest.raises(duckdb.PermissionException, match="disabled by configuration"):
                conn.execute(sql)
            print(f"DuckDB refused {label}")
        for option, sql in (
            ("enable_external_access", "SET enable_external_access = true"),
            ("allowed_paths", "SET allowed_paths = []"),
        ):
            with pytest.raises(duckdb.InvalidInputException, match="configuration has been locked"):
                conn.execute(sql)
            print(f"DuckDB refused changing {option}")
        assert not output.exists() and not attachment.exists()
        assert backend.hint_rows("SELECT count(*) FROM customers", 1) == [(40,)]
        print("No output or attached database created; customers count: 40")


def test_files_backend_matches_duckdb_detection_and_tokens(tmp_path, export_shop, demo_duckdb):
    """Intent (files-backend): CSVs use the same detection, rewrite and token SQL as DuckDB tables."""
    folder = tmp_path / "served"
    for table in ("customers", "orders", "newsletter_signups", "support_notes"):
        export_shop(table, folder / f"{table}.csv")
    key = TokenKey(TEST_KEY.encode())
    labels = []
    tokens = []
    for factory, path in ((DuckDBBackend, demo_duckdb), (FilesBackend, folder)):
        with closing(factory(str(path))) as backend:
            catalog = backend.load_catalog([])
            detect_columns(catalog.tables, [], "names", False)
            scan = ValueScan(backend, catalog, PatternDetector(), [], tmp_path / "detected.yaml", save=False)
            scan.start()
            scan.join()
            source_labels = {
                (table.name, col.name): col.kind or "clean_text"
                for table in catalog.tables for col in table.columns if col.kind or col.clean_text
            }
            labels.append(source_labels)
            gateway = Gateway(backend, catalog, key, scan=scan)
            reply = gateway.query("SELECT email FROM customers WHERE id = 1", "run_query")
            tokens.append(reply.rows)
            with pytest.raises(GatewayError) as error:
                gateway.run_query("COPY customers TO 'new.csv'")
            assert error.value.reason == "read-only"
            print(type(backend).__name__, "detected:", source_labels, "; email reply:", reply.rows)
    assert labels[0] == labels[1]
    assert labels[1]["support_notes", "note"] == "clean_text"
    assert tokens[0] == tokens[1] == [(expected_token("EMAIL", "ana.farah@example.com"),)]


@pytest.mark.parametrize(("extension", "options"), [("json", "(FORMAT JSON)"), ("parquet", "")])
def test_files_backend_detects_structured_values_without_changing_public_columns(tmp_path, export_shop, extension, options):
    """Intent (files-backend privacy rule): check structured fields for personal values, not public ones."""
    export_shop(
        "(SELECT {'delivery': email} AS payload, [email] AS tags, [id] AS route FROM customers WHERE id = 4)",
        tmp_path / f"dispatch.{extension}", options,
    )
    public = [Label("", "dispatch", "route", "PII", "public")]
    key = TokenKey(TEST_KEY.encode())
    detector = PatternDetector()
    with closing(FilesBackend(str(tmp_path))) as backend:
        catalog = backend.load_catalog([])
        detect_columns(catalog.tables, public, "names", False)
        scan = ValueScan(backend, catalog, detector, public, tmp_path / "detected.yaml", save=False)
        scan.start()
        scan.join()
        assert {c.name for c in catalog.tables[0].columns if c.clean_text} == {"payload", "tags"}
        gateway = Gateway(backend, catalog, key, column_cleaner=Cleaner(key, detector), scan=scan)
        result = gateway.query("SELECT payload, tags, route FROM dispatch", "run_query")
        token = expected_token("EMAIL", "lena.santos@example.com")
        assert result.rows == [({"delivery": token}, [token], [4])]
        print(extension, "dispatch:", result.rows)


def test_files_backend_withholds_database_diagnostic(tmp_path, export_shop):
    """Intent (files-backend privacy rule): a database error cannot send contents of an export."""
    export_shop("customers", tmp_path / "customers.csv")
    with closing(FilesBackend(str(tmp_path))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        with pytest.raises(GatewayError, match="File query details were withheld. Check the query and the served files.") as error:
            gateway.run_query("SELECT CAST(city AS INTEGER) FROM customers WHERE id = 1")
        assert "Lakeview" not in str(error.value)
        print(error.value)
