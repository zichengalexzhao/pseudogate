"""A local file, the terminal protocol and the same source over MCP."""
import io
import json
import sqlite3
from contextlib import closing

import anyio
import pytest
from mcp import Client

from pseudogate import discovery
from pseudogate.agent_cli import run
from pseudogate.backends import DatabaseError
from pseudogate.cli import _close, apply_source, build_gateway, parse_args
from pseudogate.gateway import GatewayError
from pseudogate.install import _launch_args, _source, parse_install_args
from pseudogate.rewrite import Rewritten
from pseudogate.server import build_server
from pseudogate.sqlite_backend import SQLiteBackend


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "test-key-for-synthetic-data")
    db = tmp_path / "local #1?.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE customers(id INTEGER PRIMARY KEY, email TEXT, password TEXT);
            CREATE TABLE orders(id INTEGER PRIMARY KEY, buyer INTEGER REFERENCES Customers, total REAL);
            CREATE VIEW totals AS SELECT buyer, sum(total) AS amount FROM orders GROUP BY buyer;
            INSERT INTO orders VALUES (1,1,10.5),(2,1,20),(3,2,4.5);
        """)
        con.executemany("INSERT INTO customers VALUES (?, ?, 'test-secret')",
                        [(i, f"user{i}@example.org") for i in range(1, 6)] +
                        [(6, "USER1@example.net"), (7, "bad"), (8, None)])
        con.commit()
    config = tmp_path / "gateway.yaml"
    config.write_text("detect: names\nparts:\n  customers.email: domain\n", encoding="utf-8")
    return db, ["--sqlite", str(db), "--config", str(config)]


@pytest.fixture
def gateway(shop):
    args = parse_args(shop[1])
    apply_source(args, {})
    g = build_gateway(args, value_hints=False)
    try:
        yield g
    finally:
        _close(g, drain_workers=True)


def terminal(*args, data=""):
    stdout = io.StringIO()
    code = run(list(args), io.StringIO(data), stdout)
    output = stdout.getvalue()
    assert "test-secret" not in output and "user1@example.org" not in output
    return code, [json.loads(row) for row in output.splitlines()]


def test_sqlite_protected_joins_catalog_and_parts(gateway):
    page = json.loads(gateway.schema(catalog=True))
    assert page["complete"] and page["dialect"] == "sqlite"
    assert [t[2] for t in page["index"]] == ["customers", "orders", "totals"]
    assert [1, "buyer", "INTEGER", "stored", False, [0, "id"]] in page["columns"]
    assert [0, "email_domain", "TEXT", "domain"] in page["columns"]
    assert "password" not in str(page)
    q = lambda sql: gateway.query(sql, "run_query")
    star = q("SELECT * FROM Customers ORDER BY id")
    assert star.columns == ["id", "email"] and star.rows[-1][1] is None
    token = gateway.key.token("EMAIL", "user1@example.org")
    assert star.rows[0][1] == token
    assert q("SELECT email, amount FROM customers JOIN totals ON id=buyer ORDER BY amount DESC").rows[0] == (token, 30.5)
    assert q("SELECT email_domain,count(*) FROM customers GROUP BY 1 ORDER BY 1").rows == [
        (None, 2), ("example.org", 5), ("other", 1)]
    with pytest.raises(GatewayError) as caught:
        q("SELECT id FROM customers WHERE email_domain = 'example.net'")
    assert caught.value.reason == "small-domain"
    with pytest.raises(GatewayError, match="email_domain"):
        q("SELECT lower(email) FROM customers")
    with pytest.raises(GatewayError, match="email") as caught:
        q("SELECT emial FROM customers")
    assert "password" not in str(caught.value)


def test_native_read_only_and_schema_invalidation(gateway, shop):
    db, _ = shop
    with pytest.raises(GatewayError):
        gateway.run_query("DELETE FROM orders")
    with pytest.raises(DatabaseError):
        gateway.backend.execute(Rewritten(sql="DELETE FROM orders", tables=[], uses_key=False), gateway.key, 5)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT count(*) FROM orders").fetchone() == (3,)
        con.execute("ALTER TABLE customers ADD COLUMN phone TEXT")
    with pytest.raises(GatewayError, match="Reconnect"):
        gateway.schema(catalog=True)
    with pytest.raises(GatewayError, match="Reconnect"):
        gateway.run_query("SELECT * FROM customers")


def test_setup_and_protected_terminal(shop, monkeypatch):
    db, options = shop
    assert terminal("init")[1][0]["verify"][-2:] == ["--demo", "shop"]
    assert terminal("doctor", *options)[0] == 0
    monkeypatch.setenv("PSEUDOGATE_SOURCE", "sqlite:" + str(db))
    code, replies = terminal("session", "--detected-file", str(db.with_suffix(".detected")), data='''bad
{"op":"query","sql":"DELETE FROM customers"}
{"op":"query","sql":"SELECT email FROM customers ORDER BY id LIMIT 1"}
{"op":"query","sql":"SELECT email FROM customers ORDER BY id LIMIT 1"}
''')
    assert code == 0 and replies[0]["catalog"]["dialect"] == "sqlite"
    assert replies[1]["error"]["code"] == "request"
    assert replies[2]["error"]["code"] == "read-only"
    assert replies[3] == replies[4] and replies[3]["rows"][0][0].startswith("EMAIL_")
    result = terminal("query", *options, "--max-rows", "1", data="SELECT id FROM orders ORDER BY id")[1][0]
    assert result["truncated"] and result["rows"] == [[1]]


def test_missing_source_and_diagnostics(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    assert terminal("query", data="SELECT 1")[1][0]["error"]["code"] == "no-source"
    path = tmp_path / "missing.sqlite"
    assert terminal("doctor", "--sqlite", str(path))[0] == 1
    assert not path.exists()
    assert terminal("query", "--invalid=test-secret")[0] == 2
    assert "test-secret" not in capsys.readouterr().err


def test_sqlite_catalog_over_mcp(gateway, monkeypatch, shop):
    monkeypatch.setattr(discovery, "PAGE_CHARS", 50)
    whole = terminal("catalog", *shop[1])[1][0]["catalog"]
    assert whole["complete"] and len(whole["columns"]) == whole["fields"]

    async def check():
        async with Client(build_server(gateway)) as client:
            data = await discovery.load_catalog(client)
            assert data["columns"] == whole["columns"]
            response = await client.call_tool("run_query", {"sql": "SELECT email FROM customers LIMIT 1"})
            assert "EMAIL_" in response.content[0].text and "@example" not in response.content[0].text

    anyio.run(check)


def test_install_sqlite(shop):
    db, options = shop
    for client in ("codex", "claude-code", "gemini"):
        args = parse_install_args(["--client", client, *options])
        kind, target, config = _source(args, db.parent)
        assert _launch_args(kind, target, config)[-4:] == options


def test_sqlite_spread_is_repeatable(shop):
    backend = SQLiteBackend(str(shop[0]))
    try:
        table = backend.load_catalog([]).tables[0]
        first = backend.sample(table, ["email"], 5, spread=True)
        assert len(first) == 5 and first == backend.sample(table, ["email"], 5, spread=True)
    finally:
        backend.close()


def test_dynamic_sampling_preserves_numeric_storage_and_checks_text(shop):
    db, _ = shop
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE measures(amount NUMERIC)")
        con.executemany("INSERT INTO measures VALUES (?)", [(234.48,), ("user1@example.org",)])
        con.commit()
    backend = SQLiteBackend(str(db))
    try:
        table = next(t for t in backend.load_catalog([]).tables if t.name == "measures")
        assert backend.sample(table, ["amount"], 2, cell_chars=50) == [(234.48,), ("user1@example.org",)]
    finally:
        backend.close()


def test_sqlite_phi_year_zip_join_and_dynamic_values(shop):
    db, options = shop
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE visits(id INTEGER PRIMARY KEY, patient INTEGER REFERENCES customers(id),
                                birth_date DATE, zip TEXT, charge REAL);
            INSERT INTO visits VALUES(1,1,'1990-05-11','97401',235);
            INSERT INTO visits VALUES(2,2,'1991-06-18','97403','user1@example.org');
        """)
    args = parse_args([*options, "--phi"])
    apply_source(args, {})
    g = build_gateway(args, value_hints=False)
    try:
        assert g.query("SELECT count(*) FROM visits JOIN customers ON patient=customers.id", "run_query").rows == [(2,)]
        assert g.query("SELECT birth_date, zip FROM visits ORDER BY birth_date", "run_query").rows == [
            ("1990", "974"), ("1991", "974")]
        with pytest.raises(GatewayError) as error:
            g.query("SELECT charge FROM visits", "run_query")
        assert "user1@" not in str(error.value)
        assert "email_domain" not in g.schema(catalog=True)
    finally:
        _close(g, drain_workers=True)


def test_json_catalog_revalidation_and_errors(gateway):
    from pseudogate.agent_cli import request

    first = request(gateway, {"op": "catalog"})["catalog"]
    known = request(gateway, {"op": "catalog", "version": first["version"]})["catalog"]
    assert known["unchanged"] and "columns" not in known
    assert not request(gateway, {"op": "catalog", "offset": 10, "version": "old"})["ok"]
    assert not request(gateway, {"op": "query", "sql": "SELECT 1", "config": "other"})["ok"]
    assert request(gateway, {"op": "query", "sql": "SELECT 1"})["rows"] == [(1,)]


def test_strict_sqlite_checks_non_text_and_boolean_named_secrets(shop):
    db, options = shop
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE attributes(counter INTEGER, password BOOLEAN);
            INSERT INTO attributes VALUES(42,'test-secret');
        """)
    with open(options[-1], "w", encoding="utf-8") as config:
        config.write("detect: names\nstrict: true\n")
    code, replies = terminal("query", *options, data="SELECT * FROM attributes")
    assert code == 0 and replies[0]["columns"] == ["counter"]
    assert replies[0]["rows"][0][0].startswith("TEXT_")


def test_sqlite_scan_scope_is_per_file(shop, tmp_path, monkeypatch):
    from pseudogate import cli

    monkeypatch.setattr(cli, "_cache_folder", lambda: tmp_path / "cache")
    first = parse_args(shop[1])
    second = parse_args(["--sqlite", str(tmp_path / "other.sqlite")])
    assert cli._detected_path(first) != cli._detected_path(second)
    assert cli._reveal_detected_file(second) == cli._detected_path(second)


def test_domain_guidance_distinguishes_labels_and_preserves_other_answers(shop, gateway):
    note = discovery.DOMAIN_GUIDANCE
    assert json.loads(gateway.schema(catalog=True))["domain_usage"] == note
    sql = "SELECT email_domain, count(*) FROM customers GROUP BY email_domain"
    assert note in gateway.run_query(sql)
    assert note in terminal("query", *shop[1], data=sql)[1][0]["notes"]
    assert note not in gateway.run_query("SELECT email FROM customers LIMIT 1")
    assert terminal("query", *shop[1])[1][0]["error"]["code"] == "empty-sql"


def test_terminal_protection_reports_do_not_disclose_hidden_fields(shop):
    _, options = shop
    code, replies = terminal("protection", *options)
    assert code == 0 and "password" not in str(replies)
    assert replies[0]["report"]["protection"]["automatic"] >= 1
    code, replies = terminal("session", *options, data='{"op":"protection"}\n')
    assert code == 0 and replies[0]["catalog"]["protection"] == replies[1]["report"]["protection"]
    assert replies[0]["catalog"]["version"] == replies[1]["report"]["version"]
