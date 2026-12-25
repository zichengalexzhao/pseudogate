"""The locked files backend in the approved files-backend roadmap part."""

import json
import weakref
from contextlib import closing
from threading import Event, current_thread

import duckdb
import pytest
from conftest import CUSTOMER_COUNT, ORDER_COUNT, TEST_KEY, expected_token, in_background, stopped_after

from pseudogate import files
from pseudogate.backends import DatabaseError, DuckDBBackend, QueryTimeout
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
    export_shop("customers", tmp_path / "customers.csv")
    export_shop("orders", tmp_path / "sqlite_master.parquet", "(FORMAT CSV)")
    with closing(FilesBackend(str(tmp_path))) as backend:
        catalog = backend.load_catalog([])
        assert [table.name for table in catalog.tables] == ["customers"]
        rows = backend.hint_rows("SELECT count(*) FROM customers", 1)
        assert rows == [(40,)]
        assert backend.hint_rows("SELECT current_setting('allowed_paths')", 1) == [(["pseudogate-export://0.csv"],)]
    warnings = [r.getMessage() for r in caplog.records if r.name == "pseudogate"]
    assert len(warnings) == 1 and warnings[0].startswith("Skipping 'sqlite_master.parquet': DuckDB could not read it")
    print(warnings[0], "; customers count:", rows[0][0])


def test_files_backend_rejects_colliding_table_names(tmp_path, export_shop):
    """Intent (files-backend): two filenames mapping to the same table stop startup."""
    export_shop("customers", tmp_path / "Shop Customers.csv")
    export_shop("customers", tmp_path / "shop-customers.parquet")
    with pytest.raises(ValueError, match=r"'Shop Customers\.csv'.*'shop-customers\.parquet'.*'shop_customers'") as error:
        with closing(FilesBackend(str(tmp_path))):
            pass
    print(error.value)


@pytest.mark.parametrize("lane", ["agent", "hints"])
def test_files_backend_locks_external_access_to_served_paths(tmp_path, export_shop, lane):
    """Intent (files-backend): the DuckDB engine locks I/O to the served files in both lanes."""
    folder = tmp_path / "served"
    served = export_shop("customers", folder / "customers.csv")
    unserved = export_shop("customers", folder / "customers.bak", "(FORMAT CSV)")
    outside = export_shop("customers", tmp_path / "outside.csv")
    (folder / "linked.csv").symlink_to(outside)
    output = folder / "export.csv"
    attachment = folder / "attached.duckdb"

    with closing(FilesBackend(str(folder))) as backend:
        conn = backend._con if lane == "agent" else backend._hint_con
        settings = conn.execute(
            "SELECT current_setting('allowed_paths'), current_setting('enable_external_access'), "
            "current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (["pseudogate-export://0.csv"], False, True)
        print("DuckDB", duckdb.__version__, lane, "allows only customers.csv's reader address; external access off; settings locked")
        for label, sql in (
            ("native read of a served path", f"SELECT * FROM read_csv('{served.resolve()}')"),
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
        # DuckDB can refuse its own temporary output path before it calls the read-only reader.
        with pytest.raises(duckdb.Error, match="disabled by configuration|Exports are read-only"):
            conn.execute("COPY customers TO 'pseudogate-export://0.csv'")
        print("DuckDB refused writing to a served reader address")
        assert not output.exists() and not attachment.exists()
        assert conn.execute("SELECT count(*) FROM customers").fetchone() == (CUSTOMER_COUNT,)
        print(lane, "created neither output nor attached database and still counted 40 customers")


def test_files_backend_binds_bracketed_export_as_a_literal(tmp_path, export_shop):
    """Intent (files-backend): each table reads exactly its own export, even with brackets in the name."""
    export_shop("(SELECT city FROM customers WHERE id = 1)", tmp_path / "Customers [West].csv")
    export_shop("(SELECT city FROM customers WHERE id = 4)", tmp_path / "Customers W.csv")
    with closing(FilesBackend(str(tmp_path))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        for table, expected in (("customers__west_", "Lakeview"), ("customers_w", "Milltown")):
            rows = gateway.query(f"SELECT city FROM {table}", "run_query").rows
            assert rows == [(expected,)]
            print(table, "returned only", rows[0][0])


def test_files_backend_refuses_replaced_and_edited_exports_until_restart(tmp_path, export_shop):
    """Intent (files-backend review): do not read changed files under the startup checks."""
    folder = tmp_path / "served"
    original = "(SELECT city FROM customers WHERE id = 1)"
    changed = "(SELECT city FROM customers WHERE id = 4)"
    csv = export_shop(original, folder / "customers.csv")
    document = export_shop(original, folder / "events.json")
    export_shop(original, folder / "other.parquet")
    replacement = export_shop(changed, tmp_path / "customers.csv")
    in_place = export_shop(changed, tmp_path / "events.json")
    with closing(FilesBackend(str(folder))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        for table in ("customers", "events", "other"):
            assert gateway.query(f"SELECT city FROM {table}", "run_query").rows == [("Lakeview",)]
        replacement.replace(csv)
        document.write_bytes(in_place.read_bytes())
        for table in ("customers", "events"):
            with pytest.raises(GatewayError, match="Restart pseudogate to check it again") as error:
                gateway.query(f"SELECT city FROM {table}", "run_query")
            print(table, ":", error.value)
        assert gateway.query("SELECT city FROM other", "run_query").rows == [("Lakeview",)]
    with closing(FilesBackend(str(folder))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        for table in ("customers", "events"):
            assert gateway.query(f"SELECT city FROM {table}", "run_query").rows == [("Milltown",)]
        print("The unchanged file still answered. An explicit restart read both updated files.")


@pytest.fixture
def stable_export_times(monkeypatch):
    # Keep the real device, inode, mode and size. Model a filesystem that has not reported new times.
    monkeypatch.setattr(files, "_identity", lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_size))


def test_files_backend_checks_bytes_when_write_times_do_not_change(tmp_path, export_shop, stable_export_times, monkeypatch):
    """Intent (files-backend review): detect changes even when the filesystem has not updated write times."""
    export = export_shop("(SELECT city FROM customers WHERE id = 1)", tmp_path / "served" / "customers.csv")
    replacement = export_shop("(SELECT city FROM customers WHERE id = 2)", tmp_path / "customers.csv")
    before = export.read_bytes()
    after = replacement.read_bytes()
    assert len(before) == len(after) and before != after
    monkeypatch.setattr(files, "_BLOCK_SIZE", 8)
    observed = files._Export(export, files._identity(export.lstat()))
    with files._ExportFile(observed) as initial:
        observed.fingerprints = initial.fingerprints()
    with closing(FilesBackend(str(export.parent))) as backend, files._ExportFile(observed) as opened:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        assert gateway.query("SELECT city FROM customers", "run_query").rows == [("Lakeview",)]
        opened.seek(1)
        assert opened.read(9) == before[1:10]
        export.write_bytes(after)
        assert files._identity(export.lstat()) == observed.identity
        with pytest.raises(GatewayError, match="Restart pseudogate to check it again") as error:
            gateway.run_query("SELECT city FROM customers")
        opened.seek(len(before) - 3)
        with pytest.raises(OSError, match="Restart pseudogate to check it again"):
            opened.read(3)
        print("Same size and unchanged identity fields:", error.value)
        print("The already-open reader also refused the changed block.")
        export.write_bytes(before)
        with pytest.raises(GatewayError, match="Restart pseudogate to check it again"):
            gateway.run_query("SELECT city FROM customers")
        print("Restoring the original bytes did not clear the restart requirement.")


@pytest.mark.parametrize("at_open", [False, True], ids=["removed-before-query", "removed-while-opening"])
def test_files_backend_latches_a_missing_export(tmp_path, export_shop, stable_export_times, monkeypatch, at_open):
    """Intent (files-backend review): a missing export needs a restart, even if its name is restored."""
    export = export_shop("customers", tmp_path / "served" / "customers.csv")
    moved = tmp_path / "customers.csv"
    with closing(FilesBackend(str(export.parent))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        if at_open:
            open_readonly = files._open_readonly

            def remove_during_open(path, flags):
                export.rename(moved)
                try:
                    return open_readonly(path, flags)
                finally:
                    moved.rename(export)
        else:
            export.rename(moved)
        with monkeypatch.context() as patch:
            if at_open:
                patch.setattr(files, "_open_readonly", remove_during_open)
            with pytest.raises(GatewayError, match="Restart pseudogate to check it again") as error:
                gateway.run_query("SELECT city FROM customers")
        if not at_open:
            moved.rename(export)
        with pytest.raises(GatewayError, match="Restart pseudogate to check it again"):
            gateway.run_query("SELECT city FROM customers")
        print("Removed at open:" if at_open else "Removed before query:", error.value)
        print("The export stayed unavailable after its pathname was restored.")


def test_files_backend_checks_data_pages_for_a_metadata_only_count(tmp_path, export_shop, stable_export_times, monkeypatch):
    """Intent (files-backend review): binding refuses changed blocks even if the query only needs metadata."""
    repetitions = 256
    export = export_shop(
        f"(SELECT orders.* FROM range({repetitions}) CROSS JOIN orders ORDER BY range, id)",
        tmp_path / "orders.parquet",
        "(FORMAT PARQUET, COMPRESSION UNCOMPRESSED)",
    )
    with duckdb.connect(":memory:") as con:
        page, size = con.execute(
            "SELECT data_page_offset, total_compressed_size FROM parquet_metadata(?) "
            "WHERE row_group_id = 0 AND path_in_schema = 'id'", [str(export)]
        ).fetchone()
    # Change a byte in the row data well away from the footer used for the count.
    offset = page + size // 2
    assert offset < export.stat().st_size - 65_536
    monkeypatch.setattr(files, "_BLOCK_SIZE", 4_096)
    with closing(FilesBackend(str(tmp_path))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        sql = "SELECT count(*) FROM orders"
        assert gateway.query(sql, "run_query").rows == [(ORDER_COUNT * repetitions,)]
        with export.open("r+b") as file:
            file.seek(offset)
            byte = file.read(1)[0]
            file.seek(offset)
            file.write(bytes([byte ^ 1]))
        with pytest.raises(GatewayError, match="Restart pseudogate to check it again") as error:
            gateway.run_query(sql)
        print("A count that only needs the Parquet footer refused the changed data page:", error.value)


@pytest.mark.parametrize("lane", ["agent", "hints"])
def test_files_backend_stops_verifying_at_the_query_deadline(tmp_path, export_shop, monkeypatch, lane):
    """Intent (query_timeout, files-backend review): each deadline stops verification without disabling the export."""
    export = export_shop("customers", tmp_path / "customers.csv")
    block_size = 128
    assert export.stat().st_size > block_size
    monkeypatch.setattr(files, "_BLOCK_SIZE", block_size)
    with closing(FilesBackend(str(tmp_path), timeout=30)) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        reader = backend._reader if lane == "agent" else backend._hint_reader
        read_exact = files._read_exact
        reads = []

        def expire_after_first_block(read, size):
            data = read_exact(read, size)
            reads.append(len(data))
            if len(reads) == 1:
                # Fire the real interrupt at a known block boundary without depending on disk speed.
                reader.deadline._stop()
            return data

        sql = "SELECT city FROM customers WHERE id = 1"
        with monkeypatch.context() as patch:
            patch.setattr(files, "_read_exact", expire_after_first_block)
            if lane == "agent":
                with pytest.raises(GatewayError) as error:
                    gateway.run_query(sql)
                assert str(error.value) == stopped_after(30)
            else:
                with pytest.raises(QueryTimeout) as error:
                    backend.hint_rows(sql, 1)
                assert str(error.value) == stopped_after(5)
        assert reads == [block_size]
        assert gateway.query(sql, "run_query").rows == [("Lakeview",)]
        print(lane, "verified one block before stopping. The next agent query returned Lakeview.")


def test_files_backend_hints_do_not_block_agent_queries(tmp_path, export_shop, stable_export_times, monkeypatch):
    """Intent (files-backend review): hints have a separate lane and keep the same file checks."""
    export = export_shop("customers", tmp_path / "served" / "customers.csv")
    moved = tmp_path / "customers.csv"
    with closing(FilesBackend(str(export.parent))) as backend:
        gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
        entered = Event()
        release = Event()
        hint_thread = None
        read_exact = files._read_exact

        def pause_hint(read, size):
            if current_thread() is hint_thread and not entered.is_set():
                entered.set()
                assert release.wait(5), "the test did not release the hint reader"
            return read_exact(read, size)

        def hint_count():
            nonlocal hint_thread
            hint_thread = current_thread()
            return backend.hint_rows("SELECT count(*) FROM customers", 1)

        sql = "SELECT city FROM customers WHERE id = 1"
        with monkeypatch.context() as patch:
            patch.setattr(files, "_read_exact", pause_hint)
            hint = in_background(hint_count)
            agent = None
            try:
                assert entered.wait(2), "the hint never entered the real file reader"
                agent = in_background(gateway.query, sql, "run_query")
                assert agent.result(timeout=2).rows == [("Lakeview",)]
                assert not hint.done()
            finally:
                release.set()
                hint.result(timeout=5)
                if agent is not None:
                    agent.result(timeout=5)
        assert hint.result() == [(CUSTOMER_COUNT,)]
        print("The agent returned Lakeview while the hint's file read was paused; the hint later counted 40.")
        export.rename(moved)
        with pytest.raises(DatabaseError, match="Restart pseudogate to check it again"):
            hint_count()
        moved.rename(export)
        with pytest.raises(GatewayError, match="Restart pseudogate to check it again"):
            gateway.run_query(sql)
        print("A missing export observed by the hint still needed restart in the agent query after restoration.")


def test_files_backend_is_not_retained_by_the_connection(tmp_path, export_shop):
    """Intent (files-backend review): the registered filesystem must not keep its backend alive."""
    export_shop("customers", tmp_path / "customers.csv")
    backend = FilesBackend(str(tmp_path))
    reference = weakref.ref(backend)
    with closing(backend._con):
        del backend
        assert reference() is None


def test_files_backend_rejects_a_short_block(tmp_path, export_shop):
    """Intent (files-backend review): an incomplete block is not handed to DuckDB's positional reader."""
    export = export_shop("customers", tmp_path / "customers.csv")
    with export.open("rb", buffering=0) as file:
        file.seek(-1, 2)
        with pytest.raises(OSError, match="Could not read a complete block"):
            files._read_exact(file.read, 2)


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
        "(SELECT {'delivery': email, 'api_key': CAST('00000000-0000-4000-8000-' || lpad(id::VARCHAR, 12, '0') AS UUID)} "
        "AS payload, [email] AS tags, [id] AS route FROM customers WHERE id = 4)",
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
        key_token = expected_token("SECRET", "00000000-0000-4000-8000-000000000004")
        assert len(result.rows) == 1
        payload, tags, route = result.rows[0]
        assert (json.loads(payload) if isinstance(payload, str) else payload) == {"delivery": token, "api_key": key_token}
        assert (json.loads(tags) if isinstance(tags, str) else tags) == [token]
        assert route == [4]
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


def test_files_backend_keeps_safe_token_type_guidance(tmp_path, export_shop):
    """Intent (files-backend): keep DuckDB's safe query guidance without exposing its diagnostics."""
    export_shop("customers", tmp_path / "customers.csv")
    export_shop("orders", tmp_path / "orders.parquet")
    with closing(FilesBackend(str(tmp_path))) as backend:
        catalog = backend.load_catalog([])
        detect_columns(catalog.tables, [], "names", False)
        gateway = Gateway(backend, catalog, TokenKey(TEST_KEY.encode()))
        with pytest.raises(GatewayError, match=r"birth_date comes back as a token \(DATE_\.\.\.\)") as error:
            gateway.run_query("SELECT count(*) FROM customers WHERE birth_date IN (SELECT ordered_on FROM orders)")
        assert "COUNT(DISTINCT birth_date)" in str(error.value)
        assert "Cannot compare values of type" not in str(error.value)
        print(error.value)
