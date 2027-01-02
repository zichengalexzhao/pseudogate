"""Output checks use synthetic values and no model or network."""

import json

import duckdb
import pytest
from conftest import TEST_KEY, expected_token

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


@pytest.mark.parametrize("engine", ["duckdb", "sqlite"])
@pytest.mark.parametrize("block", [False, True])
def test_terminal_paired_controls(tmp_path, engine, block, monkeypatch):
    """Synthetic detector misses alongside safe controls, all on the same connection."""
    import io
    import sqlite3
    from contextlib import closing

    cases = [
        ("Retorno a tienda@example.org", "Retorno a tienda"),
        ("Callback (213) 555-0128", "Callback queued at 09:15"),
        ("Tax identifier 000-11-2222", "Refund USD 123.40"),
        ("連絡先：patient＠example.org", "診療予約：2027-01-05"),
        (json.dumps({"events": [{"response": r'{"who":"user\u0040example.org"}'}]}),
         json.dumps({"events": [{"response": '{"status":503}'}]})),
        (json.dumps({"access_token": "synthetic-only"}), json.dumps({"status": "expired"})),
    ]
    path = tmp_path / ("control." + engine)
    connect = duckdb.connect if engine == "duckdb" else sqlite3.connect
    rows = [(i, value) for i, value in enumerate(v for pair in cases for v in pair)]
    with closing(connect(str(path))) as con:
        con.execute("CREATE TABLE events(seq INTEGER, title VARCHAR)")
        con.executemany("INSERT INTO events VALUES (?, ?)", rows)
        con.commit()
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = tmp_path / "control.yaml"
    config.write_text(f'detect: "off"\nblock_sensitive_output: {str(block).lower()}\n')
    queries = (dict(op="query", sql=f"SELECT title FROM events WHERE seq={i}") for i, _ in rows)
    requests = io.StringIO("".join(json.dumps(q) + "\n" for q in queries))
    out = io.StringIO()
    args = ["session", "--" + engine, str(path), "--config", str(config)]
    assert not agent_cli.run(args, requests, out)
    catalog, *results = map(json.loads, out.getvalue().splitlines())
    assert catalog["ok"] and len(results) == len(rows)
    for i, (flagged, safe) in enumerate(cases):
        first, second = results[i * 2:i * 2 + 2]
        if block:
            assert not first["ok"] and first["error"]["code"] == "output-inspection"
            assert "rows" not in first and flagged not in json.dumps(first, ensure_ascii=False)
        else:
            assert first["inspection"] == "possible-match" and first["rows"] == [[flagged]]
        assert second["inspection"] == "no-match" and second["rows"] == [[safe]]


@pytest.mark.parametrize("native", [False, True])
def test_only_generated_secret_replacements_avoid_credential_warnings(native):
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    source = {"api_key": "synthetic-example", "detail": 'quoted "value"'}
    protected = cleaner.clean_value(json.dumps(source), json_keys=native)
    # Construct the untracked fixture independently of the protected reply.
    # Equal bytes alone must never establish provenance.
    token = expected_token("SECRET", "synthetic-example")
    assert json.loads(protected)["api_key"] == token
    assert inspect(protected) == "no-match"
    assert inspect(str(protected)) == "possible-match"
    assert inspect({"api_key": token}) == "possible-match"
    nested = cleaner.clean_value(json.dumps([json.dumps(source)]), json_keys=native)
    assert inspect(nested) == "no-match"
    assert inspect([nested, {"password": token}]) == "possible-match"
    assert inspect(cleaner.clean_value(source)) == "no-match"
    assert inspect(cleaner.clean_value(json.dumps({**source, "note": "api_key=" + token}),
                                       json_keys=native)) == "possible-match"


def test_generated_secret_does_not_hide_untracked_assignment_on_same_row(tmp_path, monkeypatch):
    from pseudogate.freetext import PatternDetector

    monkeypatch.setattr("pseudogate.cli.Detector", PatternDetector)
    path = tmp_path / "secrets.duckdb"
    raw = "api_key=SECRET_0123456789abcdef"
    with duckdb.connect(str(path)) as con:
        con.execute("create table logs (body varchar, detail varchar)")
        con.execute("insert into logs values (?, ?)", [json.dumps({"api_key": "synthetic-example"}), raw])
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = tmp_path / "config.yaml"
    config.write_text('detect: "off"\nclean_free_text: true\nblock_sensitive_output: true\n')
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--config", str(config)]))
    try:
        clean = agent_cli.request(gateway, {"op": "query", "sql": "select body from logs"})
        assert clean["inspection"] == "no-match"
        assert json.loads(clean["rows"][0][0])["api_key"].startswith("SECRET_")
        mixed = agent_cli.request(gateway, {"op": "query", "sql": "select body, detail from logs"})
        assert not mixed["ok"] and "output-inspection" in json.dumps(mixed)
        assert "rows" not in mixed and raw not in json.dumps(mixed)
    finally:
        gateway.backend.close()
