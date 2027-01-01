"""Output checks use synthetic values and no model or network."""

import json

import duckdb
import pytest
from conftest import TEST_KEY

from pseudogate import agent_cli, inspection
from pseudogate.audit import Entry
from pseudogate.backends import DatabaseError, Result
from pseudogate.cli import build_gateway, parse_args
from pseudogate.fakes import StandInText
from pseudogate.gateway import GatewayError

EMAIL = "sample@example.org"


def inspect(cell):
    return inspection.inspect_result(Result(["v"], [(cell,)], False))


@pytest.mark.parametrize("cell", [
    EMAIL, [None, {"note": EMAIL}], {EMAIL: 4}, "相談先 sample＠example.org",
    b"555-01-9999", "(415) 555-0101", "bearer synthetic-example",
    '{"api_key":"synthetic-value"}', {"secret": "synthetic-value"},
    r'{"api\u005fkey":"synthetic-value"}',
    json.dumps(r'{"v":"sample\u0040example.org","v":"ok"}'),
])
def test_independent_patterns(cell):
    assert inspect(cell) == "possible-match"


def test_only_the_tracked_occurrence_is_excluded():
    assert inspect(StandInText(EMAIL, [(0, len(EMAIL), "token")])) == "no-match"
    assert inspect(StandInText(EMAIL + " " + EMAIL, [(0, len(EMAIL), "token")])) == "possible-match"
    assert inspection.inspect_result(Result([EMAIL], [], False)) == "possible-match"
    assert inspect([None, 42, "2026-12-31", "retry: 503", {"tool": "schedule_visit"}]) == "no-match"


def test_partial_coverage_is_explicit(monkeypatch):
    for value in (object(), b"\xff", r'{"note":"\u123"}'):
        assert inspect(value) == "incomplete"
    monkeypatch.setattr(inspection, "MAX_CHARS", 10)
    assert inspect("x" * 11) == "incomplete"
    monkeypatch.setattr(inspection, "MAX_ITEMS", 5)
    assert inspect([1, 2, 3]) == "incomplete"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "support.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("create table tickets (detail varchar)")
        con.execute("insert into tickets values (?)", [EMAIL])
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = tmp_path / "config.yaml"
    config.write_text('detect: "off"\nblock_sensitive_output: true\n')
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--config", str(config)]))
    try:
        yield gateway
    finally:
        gateway.backend.close()


QUERY = {"op": "query", "sql": "select detail from tickets"}


def test_owner_block_before_success_or_delivery(db):
    assert db.block_sensitive_output
    assert "block" == json.loads(db.schema(protection=True))["protection"]["independent_output_inspection"]
    entry = Entry("run_query", QUERY["sql"])
    with pytest.raises(GatewayError, match="withheld"):
        db.run_query(entry.sql, entry=entry)
    assert entry.result is None and entry.outcome == "withheld"
    assert entry.fields()["inspection"] == "possible-match"
    assert EMAIL not in json.dumps(entry.fields())
    with pytest.raises(GatewayError, match="withheld"):
        db.describe_table("tickets")
    reply = agent_cli.request(db, QUERY)
    assert "output-inspection" in json.dumps(reply) and EMAIL not in json.dumps(reply)
    clean = agent_cli.request(db, {"op": "query", "sql": "select count(*) from tickets"})
    assert clean["inspection"] == "no-match" and clean["rows"] == [(1,)]


def test_monitor_and_failure(db, monkeypatch):
    db.block_sensitive_output = False
    reply = agent_cli.request(db, QUERY)
    assert reply["inspection"] == "possible-match" and reply["rows"] == [(EMAIL,)]
    assert "Output inspection" in db.describe_table("tickets")
    assert "Output inspection" in db.run_query(QUERY["sql"])

    def fail(result):
        raise ValueError(EMAIL)

    monkeypatch.setattr(inspection, "inspect_result", fail)
    reply = agent_cli.request(db, QUERY)
    assert not reply["ok"] and EMAIL not in json.dumps(reply)


def test_incomplete_withheld(db, monkeypatch):
    monkeypatch.setattr(inspection, "MAX_CHARS", 1)
    with pytest.raises(GatewayError, match="withheld"):
        db.query(QUERY["sql"], "pg")


def test_block_masks_metadata_and_database_detail(db, monkeypatch):
    table = db.catalog.tables[0]
    table.description = EMAIL
    assert EMAIL not in db.list_tables()
    assert EMAIL not in db.schema()
    assert EMAIL not in db._note(EMAIL)

    def fail(*args):
        raise DatabaseError("could not convert " + EMAIL)

    monkeypatch.setattr(db.backend, "execute", fail)
    reply = agent_cli.request(db, QUERY)
    assert not reply["ok"] and EMAIL not in json.dumps(reply)


@pytest.mark.parametrize("engine", ["duckdb", "sqlite"])
def test_structured_block_preserves_expected_results(engine, monkeypatch):
    from bench.phi import structured

    def blocked(argv, stdin, stdout):
        from pathlib import Path
        config = Path(argv[argv.index("--config") + 1])
        config.write_text("block_sensitive_output: true\n" + config.read_text())
        result = agent_cli.run(argv, stdin, stdout)
        _, detail, aggregate = map(json.loads, stdout.getvalue().splitlines())
        assert detail["inspection"] == aggregate["inspection"] == "no-match"
        return result

    monkeypatch.setattr(structured, "run", blocked)
    assert structured.measure(engine)["email"] == 1000


def test_gate_requires_each_family_strictly_below_five_percent():
    from bench.phi.operational import EXPECTED, validate

    groups = {family: {"operational": n, "lost": (n - 1) // 20} for family, n in EXPECTED[200].items()}
    validate(groups, 200)
    groups["langfuse"]["lost"] += 1
    with pytest.raises(ValueError, match="langfuse"):
        validate(groups, 200)
    del groups["note"]
    with pytest.raises(ValueError, match="coverage"):
        validate(groups, 200)
