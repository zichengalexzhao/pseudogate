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
    code, replies = terminal("session", data='''bad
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
