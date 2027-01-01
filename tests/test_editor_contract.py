"""VEIL-487: local editors get the existing MCP tools and a separate guarded person path."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread, current_thread

import duckdb
import keyring.core
import pytest
from keyring.errors import KeyringLocked
from memory_keyring import MemoryKeyring
from mcp import Client, StdioServerParameters, stdio_client

from pseudogate import cli, editor, editor_person, keystore, phi, phitext
from pseudogate.backends import DuckDBBackend
from pseudogate.demo import DEMO_CONFIG, build_demo_duckdb
from pseudogate.hints import ValueHints
from pseudogate.refresh import Refresh, Rules
from pseudogate.valuescan import ValueScan

FIXTURE = json.loads(Path(__file__).with_name("fixtures").joinpath("editor-v1.json").read_text())
TEST_KEY = "pseudogate-test-key-0123456789"
TOTAL_SQL = "SELECT count(*) AS orders, sum(total) AS total FROM orders WHERE customer_id = 29"


@pytest.fixture
def shop(tmp_path, monkeypatch):
    db = build_demo_duckdb(tmp_path / "shop.duckdb")
    config = tmp_path / "pseudogate.yaml"
    config.write_text(
        DEMO_CONFIG.read_text().split("dbt_manifest:")[0]
        + "detect: off\nvalue_hints: false\nrefresh_minutes: 0\nmax_rows: 2\naudit_log: audit.jsonl\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("PSEUDOGATE_CONNECTION", raising=False)
    monkeypatch.setenv("PSEUDOGATE_SOURCE", f"duckdb:{db}")
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(config))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    return config


async def _mcp(shop, calls):
    variables = {name: os.environ[name] for name in ("PSEUDOGATE_SOURCE", "PSEUDOGATE_CONFIG", "PSEUDOGATE_TOKEN_KEY")}
    params = StdioServerParameters(command=sys.executable, args=["-I", "-m", "pseudogate"], env=variables)
    with shop.with_name("stdio.log").open("w") as log:
        async with Client(stdio_client(params, errlog=log)) as client:
            tools = (await client.list_tools()).tools
            results = [await client.call_tool(name, args) for name, args in calls]
    return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools], results


def test_gateway_v1_matches_mcp_and_keeps_the_original_refusal(shop, monkeypatch):
    expected = FIXTURE["gateway"]
    assert editor.API_VERSION == expected["version"]
    assert set(expected["capabilities"]) <= set(editor.CAPABILITIES)
    requests = [
        ("list_tables", {}),
        ("schema", {}),
        ("describe_table", {"table": "customers"}),
        ("run_query", {"sql": expected["success"]["sql"]}),
        ("run_query", {"sql": expected["refusal"]["sql"]}),
        ("run_query", {"sql": TOTAL_SQL}),
        ("schema", {"search": "customer"}),
        ("schema", {"search": ["order", "customer"]}),
        ("schema", {"protection": True}),
    ]
    mcp_tools, mcp_replies = asyncio.run(_mcp(shop, requests))
    engine_calls = []
    with editor.open_gateway() as gateway:
        tools = asyncio.run(gateway.tool_specs())
        searchable_tools = asyncio.run(gateway.tool_specs(schema_search=True))
        assert "unknown" in gateway.run_query("SELECT 1", estimate_only=True)["text"]
        replies = [getattr(gateway, name)(**args) for name, args in requests[:4]]

        def observe(call):
            def observed(*args, **kwargs):
                engine_calls.append(call.__name__)
                return call(*args, **kwargs)

            return observed

        with monkeypatch.context() as probe:
            probe.setattr(duckdb, "connect", observe(duckdb.connect))
            for name in ("execute", "sql", "query"):
                connection = duckdb.DuckDBPyConnection
                probe.setattr(connection, name, observe(getattr(connection, name)))
            replies.append(gateway.run_query(expected["refusal"]["sql"]))
        replies.append(gateway.run_query(TOTAL_SQL))
        replies.append(gateway.schema(search="customer"))
        replies.append(gateway.schema(search=["order", "customer"]))
        assert "full_name" in replies[-1]["text"] and "ordered_on" in replies[-1]["text"]
        assert replies[-1]["text"].count("main.orders(") == 1
        replies.append(gateway.schema(protection=True))
        assert json.loads(replies[-1]["text"])["protection"]["mode"] == "standard"
    assert engine_calls == []
    assert searchable_tools == mcp_tools
    assert [t for t in tools[1:] if t["name"] != "run_query"] == [
        t for t in mcp_tools[1:] if t["name"] != "run_query"
    ]
    assert set(next(t for t in tools if t["name"] == "run_query")["inputSchema"]["properties"]) == {"sql"}
    assert "Without search" not in tools[0]["description"]
    assert set(searchable_tools[0]["inputSchema"]["properties"]) == {
        "search", "offset", "catalog", "version", "protection",
    }
    assert [{"name": tool["name"], "inputSchema": tool["inputSchema"]} for tool in tools] == expected["tools"]
    assert "customers" in replies[0]["text"]
    assert "token:EMAIL" in replies[1]["text"]
    assert "Sample rows" in replies[2]["text"]
    assert replies[3] == expected["success"]["reply"]
    original = expected["refusal"]["reply"]
    alternative = (' If a different metric helps, this counts distinct whole email addresses across the table: '
                   'SELECT COUNT(DISTINCT "email") FROM "main"."customers"')
    assert replies[4] == {**original, "message": original["message"] + alternative}
    assert replies[5] == {"ok": True, "text": "| orders | total |\n| --- | --- |\n| 5 | 737.43 |\n1 row."}
    for (name, args), reply, mcp_reply in zip(requests, replies, mcp_replies, strict=True):
        assert reply["ok"] != bool(mcp_reply.is_error)
        mcp_text = "\n".join(block.text for block in mcp_reply.content)
        if args.get("protection"):
            # Each connection has its own scope and continuation version.
            local, remote = json.loads(reply["text"]), json.loads(mcp_text)
            for key in ("scope", "version"):
                assert local.pop(key) != remote.pop(key)
            assert local == remote
        elif reply["ok"]:
            assert reply["text"] == mcp_text
        else:
            assert f"Error executing tool {name}: {reply['message']}" == mcp_text
    audit = shop.with_name("audit.jsonl").read_text()
    for private in (FIXTURE["person"]["known_value"]["value"], TEST_KEY):
        assert private not in audit and private not in json.dumps(replies)
    entries = [json.loads(line) for line in audit.splitlines()]
    refusals = [entry for entry in entries if entry["sql"] == expected["refusal"]["sql"]]
    assert len(refusals) == 2
    assert all(entry["outcome"] == "refused" and entry["rewritten_sql"] is None for entry in refusals)
    assert gateway.run_query(TOTAL_SQL)["ok"] is False
    print(json.dumps({"tools": [tool["name"] for tool in tools], "success": replies[3],
                      "refusal": replies[4], "orders": replies[5], "refused_before_execution": len(refusals),
                      "duckdb_calls_during_editor_refusal": engine_calls}))


def test_editor_demo_releases_its_files_and_leaves_the_host_logger_alone(shop, tmp_path, monkeypatch):
    scratch = tmp_path / "demo-copies"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("PSEUDOGATE_SOURCE", "demo")
    with editor.open_gateway() as gateway:
        assert len(list(scratch.glob("*/*.duckdb"))) == 1
        with monkeypatch.context() as logging_probe:
            root = logging.getLogger()
            logging_probe.setattr(root, "handlers", [])
            before = root.level
            tools = asyncio.run(gateway.tool_specs())
            assert root.handlers == [] and root.level == before
        assert [tool["name"] for tool in tools] == [tool["name"] for tool in FIXTURE["gateway"]["tools"]]
    assert list(scratch.iterdir()) == []
    with pytest.raises(editor.EditorStartupError):
        with editor.open_gateway(config=shop.with_name("missing.yaml")):
            pytest.fail("Gateway started with a missing config")
    assert list(scratch.iterdir()) == []
    closed = []
    actual_close = DuckDBBackend.close

    def close(backend):
        actual_close(backend)
        closed.append(len(list(scratch.glob("*/*.duckdb"))))

    monkeypatch.setattr(DuckDBBackend, "close", close)
    invalid_labels = shop.with_name("bad-labels.yaml")
    invalid_labels.write_text(shop.read_text() + "public: [customers]\n")
    with pytest.raises(editor.EditorStartupError):
        with editor.open_gateway(config=invalid_labels):
            pytest.fail("Gateway started with an invalid public label")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "too-short")
    with pytest.raises(editor.EditorStartupError):
        with editor.open_gateway():
            pytest.fail("Gateway started with an invalid configured key")
    assert closed == [1, 1]
    assert list(scratch.iterdir()) == []
    print("Demo cleanup followed backend close on both post-open errors, and discovery left root logging unchanged.")


@pytest.mark.parametrize("caller,worker", [("editor", "hints"), ("editor", "refresh"), ("cli", "refresh")])
def test_worker_shutdown_respects_the_editor_and_cli_boundaries(shop, monkeypatch, caller, worker):
    # VEIL-487 preserves CLI shutdown while the editor owns the lifetime of all its workers.
    reading, release, closing = Event(), Event(), Event()
    events, refreshes = [], []
    method = "hint_rows" if worker == "hints" else "load_catalog"
    real_read = getattr(DuckDBBackend, method)
    real_close = DuckDBBackend.close

    def read(backend, *args, **kwargs):
        if current_thread().name == ("pseudogate-value-hints" if worker == "hints" else "pseudogate-catalog-reload"):
            # Hold the CLI's metadata return, not DuckDB's connection lock.
            if caller == "cli":
                result = real_read(backend, *args, **kwargs)
            reading.set()
            assert release.wait(5)
            if caller == "editor":
                result = real_read(backend, *args, **kwargs)
            events.append("read finished")
            return result
        return real_read(backend, *args, **kwargs)

    def close(backend):
        events.append("backend close")
        if caller == "editor":
            closing.set()
        real_close(backend)

    monkeypatch.setattr(DuckDBBackend, method, read)
    monkeypatch.setattr(DuckDBBackend, "close", close)
    config = shop.read_text()
    if worker == "hints":
        shop.write_text(config.replace("value_hints: false", "value_hints: true"))
        real_join = ValueHints.join

        def join(hints):
            closing.set()
            return real_join(hints)

        monkeypatch.setattr(ValueHints, "join", join)
    else:
        shop.write_text(config.replace("refresh_minutes: 0", "refresh_minutes: 1"))
        # Only server databases schedule reloads in production. Use the real refresh on the shop to exercise its teardown.
        monkeypatch.setattr(
            cli, "_refresh", lambda gateway, args, settings: Refresh(
                gateway, Rules([], [], [], "off", False), settings.refresh_minutes
            ),
        )
        real_start = Refresh.start

        def start(refresh):
            refreshes.append(refresh)
            owner = current_thread()
            lock, wait = refresh._lock, refresh._stopped.wait

            class ObserveDrain:
                def __enter__(self):
                    if current_thread() == owner and reading.is_set():
                        closing.set()
                    return lock.__enter__()

                def __exit__(self, *exc):
                    return lock.__exit__(*exc)

            def first_tick(_seconds):
                refresh._stopped.wait = wait
                return False

            refresh._lock = ObserveDrain()
            refresh._stopped.wait = first_tick
            real_start(refresh)

        monkeypatch.setattr(Refresh, "start", start)

    def session():
        if caller == "editor":
            with editor.open_gateway():
                assert reading.wait(5)
        else:
            args = cli.parse_args([])
            cli.apply_source(args, os.environ)
            gateway = cli._serving(cli.build_gateway(args))
            try:
                assert reading.wait(5)
            finally:
                cli._close(gateway)
            events.append("CLI returned")
            closing.set()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            finished = pool.submit(session)
            try:
                assert closing.wait(5)
            finally:
                release.set()
            finished.result(timeout=5)
    finally:
        for refresh in refreshes:
            refresh.join()
    if caller == "cli":
        assert events == ["backend close", "CLI returned", "read finished"]
    else:
        assert events == ["read finished", "backend close"]
    print(f"{caller} {worker}: {' -> '.join(events)}")


def test_editor_drains_a_scan_callback_and_a_later_scan(shop, monkeypatch):
    # The VEIL-496 shutdown check must cover the startup callback even after a reload queues a later scan.
    shop.write_text(shop.read_text() + "phi: safe_harbor\n")
    monkeypatch.setattr(phitext, "available", lambda: False)
    reads = ("startup count", "later sample")
    entered = {name: Event() for name in reads}
    release = {name: Event() for name in reads}
    workers, events, scans = {}, [], []
    real_start, real_join = ValueScan.start, Thread.join
    real_count, real_sample, real_close = DuckDBBackend.hint_rows, DuckDBBackend.sample, DuckDBBackend.close

    def start(scan, then=None):
        scans.append(scan)
        real_start(scan, then=then)

    def hold(name, read, *args, **kwargs):
        workers[name] = current_thread()
        entered[name].set()
        assert release[name].wait(5)
        rows = read(*args, **kwargs)
        assert rows
        events.append(name)
        return rows

    def count(backend, *args):
        if not entered["startup count"].is_set():
            return hold("startup count", real_count, backend, *args)
        return real_count(backend, *args)

    def sample(backend, table, *args, **kwargs):
        if table.name == "orders" and entered["startup count"].is_set():
            return hold("later sample", real_sample, backend, table, *args, **kwargs)
        return real_sample(backend, table, *args, **kwargs)

    def join(thread, timeout=None):
        for name in reads:
            if thread is workers.get(name):
                release[name].set()
        return real_join(thread, timeout)

    def close(backend):
        events.append("backend close")
        real_close(backend)

    monkeypatch.setattr(ValueScan, "start", start)
    monkeypatch.setattr(Thread, "join", join)
    monkeypatch.setattr(DuckDBBackend, "hint_rows", count)
    monkeypatch.setattr(DuckDBBackend, "sample", sample)
    monkeypatch.setattr(DuckDBBackend, "close", close)
    try:
        with editor.open_gateway():
            assert entered["startup count"].wait(5)
            scan, = scans
            orders = next(t for t in scan._backend.load_catalog([]).tables if t.name == "orders")
            phi.classify([orders], [])
            scan.add([orders], dropped_tables=[orders.display_name])
            assert entered["later sample"].wait(5)
            assert workers[reads[0]] is not workers[reads[1]]
    finally:
        for ready in release.values():
            ready.set()
        for thread in list(workers.values()):
            real_join(thread, 5)
    assert sorted(events[:-1]) == sorted(reads)
    assert events[-1] == "backend close"
    print(f"editor scan: {' -> '.join(events)}")


def test_person_v1_reads_current_rows_with_the_real_connection_limits(shop):
    person = FIXTURE["person"]
    assert editor_person.API_VERSION == person["version"]
    assert set(person["capabilities"]) <= set(editor_person.CAPABILITIES)
    result = editor_person.read_duckdb(
        "WITH current AS (SELECT id, city, email FROM customers WHERE id >= 29) SELECT * FROM current ORDER BY id"
    )
    assert result.columns == ("id", "city", "email")
    assert result.rows[0] == (29, "Brookside", person["known_value"]["value"])
    assert len(result.rows) == 2 and result.truncated is True
    settings = editor_person.read_duckdb(
        "SELECT current_setting('access_mode'), current_setting('enable_external_access'), "
        "current_setting('lock_configuration')"
    )
    assert settings.rows == (("read_only", False, True),)
    for sql in ("DELETE FROM customers", "SELECT id FROM customers; SELECT email FROM customers", "SHOW TABLES"):
        with pytest.raises(editor_person.PersonError) as error:
            editor_person.read_duckdb(sql)
        assert error.value.code == "select-only"
    count = editor_person.read_duckdb("SELECT count(*) FROM customers").rows[0][0]
    assert count == 40
    assert not shop.with_name("audit.jsonl").exists()
    print(json.dumps({"preview_columns": result.columns, "rows_returned": len(result.rows),
                      "truncated": result.truncated, "connection_settings": settings.rows[0], "customers_left": count}))


def test_person_v1_times_out_on_the_duckdb_query(shop, monkeypatch):
    shop.write_text(shop.read_text() + "query_timeout: 0.02\n")
    entered, interrupted, cancelled = Event(), Event(), Event()
    open_duckdb = editor_person._open_duckdb

    class Connection:
        def __init__(self, path):
            self.connection = open_duckdb(path)
            self.connection.create_function("wait_for_interrupt", self.wait, ["BIGINT"], "BIGINT", side_effects=True)

        def wait(self, value):
            entered.set()
            if not interrupted.wait(5):
                raise RuntimeError("Deadline did not interrupt the running query")
            return value

        def interrupt(self):
            try:
                assert entered.wait(5), "Query did not start"
                self.connection.interrupt()
            finally:
                interrupted.set()

        def execute(self, sql):
            try:
                return self.connection.execute(sql)
            except duckdb.InterruptException:
                cancelled.set()
                raise

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.connection.close()

        def __getattr__(self, name):
            return getattr(self.connection, name)

    with monkeypatch.context() as patch:
        patch.setattr(editor_person, "_open_duckdb", Connection)
        with pytest.raises(editor_person.PersonError) as error:
            editor_person.read_duckdb("SELECT sum(wait_for_interrupt(i)) FROM range(10000) AS n(i)")
    assert entered.is_set() and interrupted.is_set() and cancelled.is_set()
    assert error.value.code == "timeout"
    assert editor_person.read_duckdb("SELECT 1").rows == ((1,),)
    print(f"Over-budget person read: {error.value.code}; subsequent read succeeded.")


def test_person_cleaning_matches_the_known_value_fixture_and_checks_mode_and_key(shop, monkeypatch):
    value = FIXTURE["person"]["known_value"]
    prompt = FIXTURE["person"]["prompt"]
    assert editor_person.token_for_value(value["kind"], value["value"]) == value["token"]
    cleaned = editor_person.clean_prompt(prompt["input"])
    assert cleaned == prompt["cleaned"]
    with pytest.raises(editor_person.PersonError) as error:
        editor_person.clean_prompt(f"My token key is {TEST_KEY}")
    assert error.value.code == "cleaning" and TEST_KEY not in str(error.value)
    calls = (
        (editor_person.token_for_value, (value["kind"], value["value"])),
        (editor_person.clean_prompt, (prompt["input"],)),
        (editor_person.read_duckdb, ("SELECT email FROM customers",)),
    )
    phi = shop.with_name("phi.yaml")
    phi.write_text(shop.read_text() + "phi: safe_harbor\n")
    for call, args in calls:
        with pytest.raises(editor_person.PersonError) as error:
            call(*args, config=phi)
        assert error.value.code == "phi"
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY")
    for call, args in calls:
        with pytest.raises(editor_person.PersonError) as error:
            call(*args)
        assert error.value.code == "configured-key"
    assert not shop.with_name("audit.jsonl").exists()
    print(json.dumps({"cleaned_prompt": cleaned, "phi_refusals": len(calls), "missing_key_refusals": len(calls)}))


@pytest.fixture
def editor_store(shop, monkeypatch):
    store = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keyring.core, "_keyring_backend", store)
    monkeypatch.setenv("PSEUDOGATE_CONNECTION", "editor-demo-shop")
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY")
    return store


def test_editor_uses_the_same_saved_key_and_environment_override_for_both_paths(shop, editor_store, monkeypatch, caplog):
    # VEIL-491: exercise shared resolution and token parity without opening the system store.
    keystore.save("editor-demo-shop", keystore.TOKEN_KEY, TEST_KEY)
    override_key = "editor-demo-override-fixture-key"
    value = FIXTURE["person"]["known_value"]
    prompt = FIXTURE["person"]["prompt"]
    sql = FIXTURE["gateway"]["success"]["sql"]
    audit_file = shop.with_name("audit.jsonl")

    def matching_token(source):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="pseudogate"):
            with editor.open_gateway() as gateway:
                reply = gateway.run_query(sql)
            token = editor_person.token_for_value(value["kind"], value["value"])
            cleaned = editor_person.clean_prompt(prompt["input"])
        audit = audit_file.read_text()
        audit_file.unlink()
        assert json.loads(audit)["outcome"] == "ok"
        assert any(record.levelno == logging.INFO and record.getMessage().startswith("serving ") for record in caplog.records)
        outputs = {"reply": json.dumps(reply), "audit": audit, "log": caplog.text,
                   "person token": token, "cleaned prompt": cleaned}
        for surface, output in outputs.items():
            if any(key in output for key in (TEST_KEY, override_key)):
                pytest.fail(f"{source} exposed a configured key in the {surface}", pytrace=False)
        assert reply["ok"] and f"| {token} |" in reply["text"]
        assert cleaned == prompt["input"].replace(value["value"], token)
        return token

    saved = matching_token("saved key")
    assert saved == value["token"]
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", override_key)
    override = matching_token("environment override")
    assert override != saved
    print(json.dumps({"saved_key_matching_token": saved, "environment_override_matching_token": override,
                      "checked_for_key_exposure": ["reply", "audit", "info log", "person token", "cleaned prompt"]}))


@pytest.mark.parametrize("store_state", ["missing", "locked"])
def test_person_denies_all_utilities_without_a_readable_saved_key(editor_store, monkeypatch, store_state):
    store = editor_store
    if store_state == "locked":
        keystore.save("editor-demo-shop", keystore.TOKEN_KEY, TEST_KEY)

        def locked(*args):
            raise KeyringLocked("The test store is locked.")

        monkeypatch.setattr(store, "get_password", locked)
    value = FIXTURE["person"]["known_value"]
    prompt = FIXTURE["person"]["prompt"]
    calls = (
        (editor_person.token_for_value, (value["kind"], value["value"])),
        (editor_person.clean_prompt, (prompt["input"],)),
        (editor_person.read_duckdb, ("SELECT email FROM customers",)),
    )
    for call, args in calls:
        with pytest.raises(editor_person.PersonError) as error:
            call(*args)
        assert error.value.code == "configured-key" and TEST_KEY not in str(error.value)
    print(f"{store_state} saved key: all three person utilities returned configured-key refusals.")


@pytest.mark.parametrize("command,args", [("token", ["EMAIL"]), ("reveal", [FIXTURE["person"]["known_value"]["token"]])])
def test_cli_still_requires_a_terminal(shop, command, args):
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pseudogate", command, *args], input="", capture_output=True, text=True
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "runs only when its input and output are a terminal" in result.stderr
    assert not shop.with_name("audit.jsonl").exists()
    print(f"{command}: exit {result.returncode}, empty stdout, terminal-only refusal.")


def test_same_cohort_and_zero_activity_over_editor_and_stdio(shop):
    from conftest import table_rows

    shop.write_text(shop.read_text().replace("max_rows: 2", "max_rows: 10"))
    june = """
        SELECT c.email, SUM(o.total) AS revenue
        FROM customers c JOIN orders o ON c.id = o.customer_id
        WHERE o.status = 'delivered' AND o.ordered_on >= DATE '2025-06-01'
          AND o.ordered_on < DATE '2025-07-01'
        GROUP BY c.email ORDER BY revenue DESC LIMIT 5
    """
    with editor.open_gateway() as gateway:
        first = gateway.run_query(june)["text"]
        ranked = table_rows(first)
        assert [amount for _, amount in ranked] == ["223.03", "198.54", "169.41", "143.27", "64.89"]
        labels = [label for label, _ in ranked]
        assert len(set(labels)) == 5 and all(label.startswith("EMAIL_") for label in labels)
        cohort = ", ".join(f"'{label}'" for label in labels)
        may = f"""
            SELECT c.email, COALESCE(SUM(o.total), 0) AS revenue
            FROM customers c LEFT JOIN orders o ON c.id = o.customer_id
              AND o.status = 'delivered' AND o.ordered_on >= DATE '2025-05-01'
              AND o.ordered_on < DATE '2025-06-01'
            WHERE c.email IN ({cohort}) GROUP BY c.email
        """
        second = gateway.run_query(may)["text"]
    _, results = asyncio.run(_mcp(shop, [("run_query", {"sql": sql}) for sql in (june, may)]))
    assert all(not result.is_error for result in results)
    assert table_rows(results[0].content[0].text) == ranked
    for reply in (second, results[1].content[0].text):
        rows = table_rows(reply)
        assert len(rows) == 5 and set(dict(rows)) == set(labels)
        assert [dict(rows)[label] for label in labels] == ["221.18", "0.00", "0.00", "0.00", "0.00"]
    entries = [json.loads(line) for line in shop.with_name("audit.jsonl").read_text().splitlines()]
    assert [e["sql"].strip() for e in entries] == [june.strip(), may.strip()] * 2
    assert all(e["rewritten_sql"] and TEST_KEY not in str(e) for e in entries)


@pytest.mark.parametrize("field", ["status", "LOWER(status)", "UPPER(status)"])
def test_aggregate_scope_note_is_the_same_in_editor_and_mcp(shop, field):
    from conftest import table_rows

    # The wrong population happens to give the same winner and amount.
    base = """SELECT customer_id, SUM(total) AS amount FROM orders
              WHERE ordered_on >= DATE '2025-06-01' AND ordered_on < DATE '2025-07-01'"""
    rank = " GROUP BY customer_id ORDER BY amount DESC LIMIT 1"
    values = "'shipped', 'returned'"
    if field == "UPPER(status)":
        values = values.upper()
    limited = base + f" AND ({field} IN ({values}))" + rank
    queries = [limited, base + rank]
    with editor.open_gateway() as gateway:
        replies = [gateway.run_query(sql)["text"] for sql in queries]
    _, results = asyncio.run(_mcp(shop, [("run_query", {"sql": sql}) for sql in queries]))
    assert replies == [r.content[0].text for r in results]
    assert table_rows(replies[0]) == table_rows(replies[1]) == [["27", "234.48"]]
    assert "IN filter excludes unlisted values" in replies[0]
    assert "shipped" not in replies[0].lower() and "returned" not in replies[0].lower()
    assert "IN filter" not in replies[1]
    assert len(shop.with_name("audit.jsonl").read_text().splitlines()) == 4


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM orders WHERE status NOT IN ('a','b')",
    "SELECT COUNT(*) FROM orders WHERE status IN ('a','b') OR id = 1000",
    "SELECT COUNT(*) FROM orders WHERE id IN (1000,1001)",
    "SELECT COUNT(*) FROM orders WHERE status IN (SELECT status FROM orders)",
    "SELECT status FROM orders WHERE status IN ('a','b')",
    "SELECT (SELECT COUNT(*) FROM orders) FROM orders WHERE status IN ('a','b')",
    "SELECT COUNT(*) FROM customers WHERE email IN ('EMAIL_0000000000000001','EMAIL_0000000000000002')",
])
def test_scope_note_skips_other_filters_and_protected_cohorts(shop, sql):
    with editor.open_gateway() as gateway:
        result = gateway.run_query(sql)
    assert result["ok"] and "IN filter" not in result["text"]
