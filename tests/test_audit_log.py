"""The audit log: one JSON line per query, and never a value.

Intent: the project's plan asks for an audit log, turned on by a config path, holding one
JSON line per query with the time, the client's name, the original and rewritten SQL, the
tables and columns touched, the token kinds, how each column was labelled or detected and
the row count, and never a result value. Its check: the log holds no values. The plan's MySQL
proof part runs that check on MySQL and MariaDB too.
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

import anyio
import duckdb
import pytest
from conftest import DETECTED_FILE, TEST_KEY, TOP_CUSTOMER, open_gateway
from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import Implementation

from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import DEMO_CONFIG, SHOP_SQL
from pseudogate.gateway import GatewayError

TOP_CUSTOMERS_SQL = (
    "SELECT c.email, count(*) AS n_orders FROM customers c JOIN orders o ON o.customer_id = c.id "
    "GROUP BY 1 ORDER BY 2 DESC LIMIT 3"
)
TYPED_FILTER_SQL = "SELECT id FROM customers WHERE email = 'a@b.com'"
REJECTED_SQL = "SELECT CAST(city AS INTEGER) FROM customers"  # the database's error quotes a city
# Queries the database rejects over stored text. MySQL and MariaDB read text that is not a number
# as 0 instead of failing, so there the subtraction after the cast fails.
REJECTED_OVER_TEXT = {
    "duckdb": REJECTED_SQL,
    "postgres": REJECTED_SQL,
    "mysql": "SELECT CAST(city AS UNSIGNED) - 1 FROM customers",
}
# The value scan finds email addresses and phone numbers in the note, even without the presidio
# extra, so a cast of it is refused before the database runs it.
NOTE_CAST = {
    "duckdb": "SELECT CAST(note AS INTEGER) FROM support_notes",
    "postgres": "SELECT CAST(note AS INTEGER) FROM support_notes",
    "mysql": "SELECT CAST(note AS UNSIGNED) - 1 FROM support_notes",
}
FIELDS = [
    "time", "client", "user", "tool", "outcome", "reason", "sql", "rewritten_sql", "tables", "columns",
    "token_kinds", "rows", "truncated", "ms",
]
SCHEMA = {"duckdb": "main", "postgres": "public"}


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def column(table: str, name: str, kind: str | None = None, how: str | None = None) -> dict:
    return {"table": table, "column": name, "kind": kind, "how": how}


def demo_values() -> list[str]:
    """Every text and date value stored in the demo shop, personal or not."""
    with duckdb.connect() as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
        cells = con.execute(
            "SELECT DISTINCT v FROM ("
            "SELECT unnest([full_name, email, phone, CAST(birth_date AS VARCHAR), city, CAST(signed_up_on AS VARCHAR)]) AS v FROM customers "
            "UNION ALL SELECT unnest([CAST(ordered_on AS VARCHAR), status]) FROM orders "
            "UNION ALL SELECT unnest([email, CAST(signed_up_on AS VARCHAR), source]) FROM newsletter_signups "
            "UNION ALL SELECT note FROM support_notes) WHERE v IS NOT NULL"
        ).fetchall()
    return sorted(value for (value,) in cells)


@pytest.fixture
def audited(backend_source, monkeypatch, tmp_path):
    log = tmp_path / "audit.jsonl"
    gateway = open_gateway(*backend_source, "--audit-log", str(log), monkeypatch=monkeypatch)
    sent = []
    execute = gateway.backend.execute

    def watched(query, *rest):
        sent.append(query.sql)
        return execute(query, *rest)

    monkeypatch.setattr(gateway.backend, "execute", watched)
    yield gateway, log, sent
    gateway.backend.close()
    gateway.audit.close()


def test_each_query_writes_one_line(audited, backend_source):
    gateway, log, sent = audited
    customers, orders = f"{SCHEMA[backend_source[0]]}.customers", f"{SCHEMA[backend_source[0]]}.orders"
    gateway.list_tables()
    gateway.run_query(TOP_CUSTOMERS_SQL)
    gateway.describe_table("customers")
    for refused in (TYPED_FILTER_SQL, "DELETE FROM orders", REJECTED_SQL):
        with pytest.raises(GatewayError):
            gateway.run_query(refused)

    top, described, typed, write, rejected = lines(log)  # list_tables reads no rows and writes no line
    assert all(list(line) == FIELDS for line in (top, described, typed, write, rejected))
    assert {line["client"] for line in (top, described, typed, write, rejected)} == {None}
    assert [line["user"] for line in (top, described, typed, write, rejected)] == [None] * 5  # set only over HTTP

    assert datetime.datetime.fromisoformat(top["time"].replace("Z", "+00:00")).tzinfo is not None
    assert top["tool"] == "run_query"
    assert (top["outcome"], top["reason"]) == ("ok", None)
    assert top["sql"] == TOP_CUSTOMERS_SQL
    assert top["rewritten_sql"] == sent[0]
    assert top["tables"] == [customers, orders]
    assert top["columns"] == [
        column(customers, "id"),
        column(customers, "email", "EMAIL", "config"),
        column(orders, "customer_id"),
    ]
    assert top["token_kinds"] == ["EMAIL"]
    assert (top["rows"], top["truncated"]) == (3, False)
    assert isinstance(top["ms"], int)

    assert described["tool"] == "describe_table"
    assert described["rewritten_sql"] == sent[1]
    assert described["tables"] == [customers]
    assert [c["column"] for c in described["columns"]] == [
        "id", "full_name", "email", "phone", "birth_date", "city", "signed_up_on",
    ]
    assert described["token_kinds"] == ["DATE", "EMAIL", "PERSON", "PHONE"]
    assert described["rows"] == 3

    for line, reason, sql in ((typed, "typed-filter", TYPED_FILTER_SQL), (write, "read-only", "DELETE FROM orders")):
        assert (line["outcome"], line["reason"], line["sql"]) == ("refused", reason, sql)
        assert (line["rewritten_sql"], line["tables"], line["columns"], line["rows"]) == (None, [], [], None)

    assert (rejected["outcome"], rejected["reason"]) == ("error", None)
    assert rejected["rewritten_sql"] == sent[2]
    assert rejected["columns"] == [column(customers, "city")]
    assert rejected["rows"] is None
    assert len(sent) == 3


def test_the_log_holds_no_stored_value(shop_source, monkeypatch, tmp_path):
    log = tmp_path / "audit.jsonl"
    gateway = open_gateway(*shop_source, "--audit-log", str(log), monkeypatch=monkeypatch)
    try:
        for table in ("customers", "orders", "newsletter_signups", "support_notes"):
            gateway.describe_table(table)
            gateway.run_query(f"SELECT * FROM {table}")
        gateway.run_query(f"SELECT full_name, email, phone, birth_date, city FROM customers WHERE id = {TOP_CUSTOMER['id']}")
        with pytest.raises(GatewayError, match="The database rejected the query"):
            gateway.run_query(REJECTED_OVER_TEXT[shop_source[0]])
        with pytest.raises(GatewayError, match="pseudogate cleans after the query runs"):
            gateway.run_query(NOTE_CAST[shop_source[0]])
    finally:
        gateway.backend.close()
        gateway.audit.close()

    written = lines(log)
    assert [(line["outcome"], line["reason"]) for line in written] == [("ok", None)] * 9 + [("error", None), ("refused", "free-text")]
    # The time field is the clock's, and a demo date could fall on today.
    text = "\n".join(json.dumps({k: v for k, v in line.items() if k != "time"}, ensure_ascii=False) for line in written)
    values = demo_values()
    assert TOP_CUSTOMER["email"] in values and "Lakeview" in values
    assert [value for value in values if value in text] == []


@pytest.mark.parametrize("sql", ["SELECT COLUMNS('e.*') FROM customers", "SELECT COLUMNS(c -> c LIKE '%mail%') FROM customers"])
def test_a_columns_pattern_counts_every_column(demo_duckdb, monkeypatch, tmp_path, sql):
    """DuckDB's COLUMNS() picks columns by a pattern, so the line lists every column of the table."""
    gateway = open_gateway("duckdb", str(demo_duckdb), "--audit-log", str(tmp_path / "audit.jsonl"), monkeypatch=monkeypatch)
    gateway.run_query(sql)
    gateway.audit.close()
    gateway.backend.close()
    assert [c["column"] for c in lines(tmp_path / "audit.jsonl")[0]["columns"]] == [
        "id", "full_name", "email", "phone", "birth_date", "city", "signed_up_on",
    ]


def test_the_log_names_the_mcp_client(tmp_path):
    log = tmp_path / "audit.jsonl"

    async def session():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "pseudogate", "--demo", "--audit-log", str(log)],
            env={"PSEUDOGATE_TOKEN_KEY": TEST_KEY},
        )
        with (tmp_path / "server.log").open("a", encoding="utf-8") as errlog:
            async with Client(
                stdio_client(params, errlog=errlog), client_info=Implementation(name="audit-test-agent", version="1.0")
            ) as client:
                # A started server checks values in the background and refuses queries on a
                # table until it is checked; an agent retries, and so does this client.
                for _ in range(120):
                    result = await client.call_tool("run_query", {"sql": TOP_CUSTOMERS_SQL})
                    if not result.is_error:
                        break
                    await anyio.sleep(0.5)

    anyio.run(session)
    written = lines(log)
    assert written[-1]["outcome"] == "ok"
    assert {line["client"] for line in written} == {"audit-test-agent"}


def test_a_config_path_turns_the_log_on_beside_the_config(tmp_path, demo_duckdb, monkeypatch):
    folder = tmp_path / "settings"
    folder.mkdir()
    config = folder / "pseudogate.yaml"
    config.write_text(DEMO_CONFIG.read_text(encoding="utf-8") + "audit_log: queries.jsonl\n", encoding="utf-8")
    (folder / "manifest.json").write_text((DEMO_CONFIG.parent / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(
        parse_args(["--duckdb", str(demo_duckdb), "--config", str(config), "--detected-file", str(DETECTED_FILE[0])])
    )
    gateway.scan.join()  # the value scan still reads from the backend this test closes
    gateway.run_query("SELECT count(*) FROM orders")
    gateway.audit.close()
    gateway.backend.close()
    assert [line["sql"] for line in lines(folder / "queries.jsonl")] == ["SELECT count(*) FROM orders"]
    assert list(elsewhere.iterdir()) == []


def write_config(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "pseudogate.yaml"
    config.write_text(text + "audit_log: audit.jsonl\n", encoding="utf-8")
    return config


def start(database: Path, config: Path, monkeypatch):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = ["--duckdb", str(database), "--config", str(config), "--detected-file", str(DETECTED_FILE[0])]
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()
    return gateway


def read_columns(gateway, sql: str) -> list[dict]:
    gateway.run_query(sql)
    return lines(gateway.audit.path)[-1]["columns"]


def test_how_names_the_label_that_set_each_column(tmp_path, demo_duckdb, monkeypatch):
    (tmp_path / "manifest.json").write_text((DEMO_CONFIG.parent / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    config = write_config(tmp_path, "personal:\n  customers.full_name: PERSON\ndbt_manifest: manifest.json\n")
    gateway = start(demo_duckdb, config, monkeypatch)
    assert read_columns(gateway, "SELECT full_name, email, city FROM customers") == [
        column("main.customers", "full_name", "PERSON", "config"),
        column("main.customers", "email", "EMAIL", "dbt"),
        column("main.customers", "city"),
    ]


def test_how_names_columns_found_by_name_and_those_listed_public(tmp_path, demo_duckdb, monkeypatch):
    gateway = start(demo_duckdb, write_config(tmp_path, "detect: names\npublic:\n  - customers.phone\n"), monkeypatch)
    assert read_columns(gateway, "SELECT email, phone, city FROM customers") == [
        column("main.customers", "email", "EMAIL", "name"),
        column("main.customers", "phone", None, "public"),
        column("main.customers", "city"),
    ]


def test_how_names_columns_found_by_value(tmp_path, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    database = tmp_path / "shop.duckdb"
    with duckdb.connect(str(database)) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
        con.execute("CREATE TABLE contacts AS SELECT email AS box, city FROM customers")
    gateway = start(database, write_config(tmp_path, "detect: values\n"), monkeypatch)
    assert read_columns(gateway, "SELECT box FROM contacts") == [column("main.contacts", "box", "EMAIL", "values")]
    assert read_columns(gateway, "SELECT note FROM support_notes") == [
        column("main.support_notes", "note", "free_text", "values")
    ]


def test_a_struct_field_read_counts_its_column(tmp_path, monkeypatch):
    # Review of the PHI text change found intake.name, which sqlglot reads as a column named
    # name qualified by intake, left intake out of the columns read.
    database = tmp_path / "intake.duckdb"
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE TABLE visits (id INTEGER, intake STRUCT(name VARCHAR, reason VARCHAR))")
        con.execute("INSERT INTO visits VALUES (1, {'name': 'Zebadiah Quux', 'reason': 'Walks with a cane'})")
    gateway = start(database, write_config(tmp_path, 'detect: "off"\n'), monkeypatch)
    try:
        assert read_columns(gateway, "SELECT intake.name FROM visits") == [column("main.visits", "intake")]
        assert read_columns(gateway, "SELECT v.intake.reason FROM visits v") == [column("main.visits", "intake")]
        assert read_columns(gateway, "SELECT visits.id FROM visits") == [column("main.visits", "id")]
    finally:
        gateway.backend.close()
        gateway.audit.close()


def test_a_result_is_withheld_when_its_line_cannot_be_written(audited):
    gateway, log, _ = audited
    gateway.audit._file.close()  # as when the disk holding the log goes away
    with pytest.raises(GatewayError, match="withheld because pseudogate could not write its audit log") as withheld:
        gateway.run_query(f"SELECT city FROM customers WHERE id = {TOP_CUSTOMER['id']}")
    assert "Milltown" not in str(withheld.value)
