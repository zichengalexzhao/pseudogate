import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
import sqlglot
from jsonschema import Draft202012Validator, ValidationError

from conftest import CUSTOMER_COUNT, ORDER_COUNT, POSTGRES_DSN, TEST_KEY, expected_token
from pseudogate import cli, editor
from pseudogate.backends import PostgresBackend
from pseudogate.freetext import Cleaner
from pseudogate.groups import Rule
from pseudogate.refresh import Refresh
from scripts import replay_editor_phase1
from scripts.replay_editor_phase1 import check_replay, decode, encode, load_fixture, verify_export

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def phase1():
    return load_fixture(FIXTURES / "editor-phase1-postgres.json", FIXTURES / "editor-phase1-wheel.example.json")


def test_editor_phase1_keeps_the_historical_replay_and_provenance_separate():
    # The Studio v1 wire pins the original export's bytes, not Gateway's development fixture.
    historical = (FIXTURES / "editor-v1-studio.json").read_bytes()
    assert hashlib.sha256(historical).hexdigest() == "692dc8dcb64635f5a141075509ce78a91676eeb468af30a4448a565c4bfb7cb9"
    legacy = json.loads((FIXTURES / "editor-v1.json").read_bytes())
    studio = json.loads(historical)
    assert {k: v for k, v in legacy.items() if k != "provenance"} == {
        k: v for k, v in studio.items() if k != "provenance"
    }

    manifest = json.loads((FIXTURES / "editor-phase1-wheel.example.json").read_bytes())
    pin = manifest["contract"]
    assert pin["fixture"] == "editor-phase1-postgres.json"
    assert (pin["profile"], pin["profile_version"]) == ("editor-postgres-phase1", 1)
    assert (manifest["status"], manifest["wheel"], manifest["qualification"]) == ("unqualified", None, None)


def test_editor_phase1_replay_preserves_typed_receipts_and_links(phase1, tmp_path):
    schema, expected, _digest = phase1
    export = tmp_path / "replay.json"
    check_replay(schema, expected)
    export.write_bytes(encode(expected))
    replay = verify_export(schema, expected, export.read_bytes())
    open_event, = (event for event in replay["events"] if event["kind"] == "session_opened")
    catalog, = (event for event in replay["events"] if event["kind"] == "catalog")
    read, = (event for event in replay["events"] if event["kind"] == "protected_read")
    closed, = (event for event in replay["events"] if event["kind"] == "session_closed")
    assert {event["link"]["session_id"] for event in (open_event, catalog, read, closed)} == {
        open_event["link"]["session_id"]
    }
    assert catalog["link"]["query_id"] is None and catalog["link"]["turn_id"] == read["link"]["turn_id"]
    assert read["receipt"]["truncated"] == {"state": "available", "value": False}
    assert read["receipt"]["bytes_scanned"] == {"state": "unavailable", "reason": "unsupported"}
    assert read["reply"] == json.loads((FIXTURES / "editor-v1.json").read_bytes())["gateway"]["success"]["reply"]
    links = [event["link"] for event in replay["events"]]
    for field in ("action_id", "query_id"):
        ids = [link[field] for link in links if link[field] is not None]
        assert len(ids) == len(set(ids))
    failures = {(event["operation"], event["failure"]["code"]): event
                for event in replay["events"] if event["kind"] == "failed"}
    assert set(failures) == {
        ("negotiate", "incompatible_profile"), ("open", "source_unavailable"), ("open", "protection_unavailable"),
        ("read", "invalid_sql"), ("read", "read_only"), ("read", "unknown_table"), ("read", "timeout"),
        ("read", "cancelled"), ("read", "protection_unavailable"), ("read", "session_closed"),
    }
    assert failures["read", "read_only"]["receipt"]["executed_sql"] == {
        "state": "unavailable", "reason": "not_applicable"
    }
    assert failures["read", "session_closed"]["receipt"] is None
    print(json.dumps({"profile": replay["profile"], "engine": replay["engine"], "events": len(links),
                      "failures": sorted(failures), "catalog_kind": catalog["receipt"]["kind"],
                      "read_kind": read["receipt"]["kind"], "protected_reply": read["reply"],
                      "unavailable_bytes": read["receipt"]["bytes_scanned"]}))


@pytest.mark.parametrize("control", [
    "wrong-profile", "catalog-query-id", "missing-query-id", "raw-sql-key", "missing-measurement",
    "invented-zero", "free-form-error", "startup-query-receipt", "successful-failed-receipt",
    "startup-session", "failed-catalog-query-id", "failed-query-ids", "timeout-as-cancelled",
    "catalog-delivered-count", "failed-delivered-truncation", "phi-configured-key", "scope-without-cleaning",
    "dotted-table-string", "catalog-sql-display", "read-only-executed", "read-only-error",
])
def test_editor_phase1_schema_rejects_incompatible_records(phase1, control):
    # The approved receipt and protection contract must not claim observations it did not make.
    schema, replay, _digest = phase1
    read = next(event for event in replay["events"] if event["kind"] == "protected_read")
    catalog = next(event for event in replay["events"] if event["kind"] == "catalog")
    failure = next(event for event in replay["events"] if event["kind"] == "failed")
    if control == "wrong-profile":
        replay["profile"] = "studio-v1"
    elif control == "catalog-query-id":
        catalog["link"]["query_id"] = read["link"]["query_id"]
    elif control == "missing-query-id":
        read["link"]["query_id"] = None
    elif control == "raw-sql-key":
        read["receipt"]["sql"] = "SELECT email FROM public.customers WHERE id = 29"
    elif control == "missing-measurement":
        del read["receipt"]["bytes_scanned"]
    elif control == "invented-zero":
        read["receipt"]["bytes_scanned"]["value"] = 0
    elif control == "free-form-error":
        failure["failure"]["message"] = "The orders table is unavailable."
    elif control == "startup-query-receipt":
        refusal = next(event for event in replay["events"] if event.get("failure", {}).get("code") == "read_only")
        failure["receipt"] = refusal["receipt"]
    elif control == "successful-failed-receipt":
        next(event for event in replay["events"] if event.get("operation") == "read")["receipt"]["outcome"] = "ok"
    elif control == "startup-session":
        failure["link"]["session_id"] = read["link"]["session_id"]
    elif control == "failed-catalog-query-id":
        failure.update(operation="catalog", link=read["link"])
    elif control == "failed-query-ids":
        refused = next(event for event in replay["events"] if event.get("operation") == "read")
        refused["link"].update(session_id=None, query_id=None)
    elif control == "timeout-as-cancelled":
        next(event for event in replay["events"] if event.get("failure", {}).get("code") == "timeout")["receipt"][
            "outcome"] = "cancelled"
    elif control == "catalog-delivered-count":
        catalog["receipt"]["row_count"] = read["receipt"]["row_count"]
    elif control == "failed-delivered-truncation":
        next(event for event in replay["events"] if event.get("operation") == "read")["receipt"][
            "truncated"] = read["receipt"]["truncated"]
    elif control == "phi-configured-key":
        next(event for event in replay["events"] if event["kind"] == "session_opened")["protection"]["mode"] = "phi"
    elif control == "scope-without-cleaning":
        protection = next(event for event in replay["events"] if event["kind"] == "session_opened")["protection"]
        protection["text_cleaning"]["scope"] = "marked_columns"
    elif control == "dotted-table-string":
        catalog["tables"][0]["table"] = "public.customers"
    elif control == "catalog-sql-display":
        catalog["receipt"]["requested_sql"] = read["receipt"]["requested_sql"]
    else:
        refusal = next(event for event in replay["events"] if event.get("failure", {}).get("code") == "read_only")
        if control == "read-only-executed":
            refusal["receipt"]["executed_sql"] = {"state": "available", "value": ["SELECT email FROM public.customers"]}
        else:
            refusal["receipt"]["outcome"] = "error"
    with pytest.raises(ValidationError):
        check_replay(schema, replay)


def test_editor_phase1_import_checks_exact_pinned_bytes(tmp_path):
    source = FIXTURES / "editor-phase1-postgres.json"
    candidate = tmp_path / source.name
    candidate.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="does not match its contract pin"):
        load_fixture(candidate, FIXTURES / "editor-phase1-wheel.example.json")


def test_editor_phase1_preserves_the_existing_text_cleaning_scopes(phase1):
    schema, replay, _digest = phase1
    protection = next(event["protection"] for event in replay["events"] if event["kind"] == "session_opened")
    for scope in ("marked_columns", "all_returned_text"):
        protection["text_cleaning"] = {"detector": "model", "scope": scope}
        imported = verify_export(schema, replay, encode(replay))
        opened = next(event for event in imported["events"] if event["kind"] == "session_opened")
        assert opened["protection"]["text_cleaning"] == {"detector": "model", "scope": scope}


@pytest.mark.parametrize(("field", "replacement"), [("truncated", True), ("row_count", 1.0)])
def test_editor_phase1_import_rejects_a_writer_that_loses_a_valid_observation(phase1, tmp_path, monkeypatch,
                                                                           field, replacement):
    def lossy_writer(replay):
        altered = decode(encode(replay))
        read = next(event for event in altered["events"] if event["kind"] == "protected_read")
        read["receipt"][field]["value"] = replacement
        return encode(altered)

    monkeypatch.setattr(replay_editor_phase1, "encode", lossy_writer)
    export = tmp_path / "replay.json"
    with pytest.raises(SystemExit) as error:
        replay_editor_phase1.main([str(FIXTURES / "editor-phase1-postgres.json"),
                                   str(FIXTURES / "editor-phase1-wheel.example.json"), str(export)])
    assert error.value.code == 1
    check_replay(phase1[0], decode(export.read_bytes()))


def test_editor_phase1_import_preserves_distinct_quoted_postgres_names(phase1):
    schema, replay, _digest = phase1
    catalog = next(event for event in replay["events"] if event["kind"] == "catalog")
    catalog["tables"] = [
        {"table": {"schema": "Shop.East", "table": "customers"}, "columns": catalog["tables"][0]["columns"]},
        {"table": {"schema": "Shop", "table": "East.customers"}, "columns": catalog["tables"][0]["columns"]},
    ]
    imported = verify_export(schema, replay, encode(replay))
    tables = next(event["tables"] for event in imported["events"] if event["kind"] == "catalog")
    assert [(entry["table"]["schema"], entry["table"]["table"]) for entry in tables] == [
        ("Shop.East", "customers"), ("Shop", "East.customers"),
    ]


@pytest.mark.parametrize("field", ["action_id", "query_id"])
def test_editor_phase1_import_rejects_duplicate_correlations(phase1, field):
    schema, replay, _digest = phase1
    read = next(event for event in replay["events"] if event["kind"] == "protected_read")
    refused = next(event for event in replay["events"] if event.get("operation") == "read")
    refused["link"][field] = read["link"][field]
    with pytest.raises(ValueError, match="reuses an action or query ID"):
        check_replay(schema, replay)


def test_editor_phase1_import_rejects_a_turn_crossing_live_sessions(phase1):
    schema, replay, _digest = phase1
    events = replay["events"]
    open_event = next(event for event in events if event["kind"] == "session_opened")
    read = next(event for event in events if event["kind"] == "protected_read")
    session = "ses_780c6fa65b944cd786ea4066e0eb1f59"
    other_open = {**open_event, "link": {**open_event["link"], "session_id": session,
                                         "action_id": "act_eac35315ae8846f2844f191c556075ba"}}
    events.insert(events.index(open_event) + 1, other_open)
    read["link"]["session_id"] = session
    with pytest.raises(ValueError, match="crosses session boundaries"):
        check_replay(schema, replay)


def test_editor_phase1_import_rejects_activity_after_close(phase1):
    schema, replay, _digest = phase1
    events = replay["events"]
    read = next(event for event in events if event["kind"] == "protected_read")
    events.remove(read)
    events.append(read)
    with pytest.raises(ValueError, match="closed session cannot admit activity"):
        check_replay(schema, replay)


def test_editor_phase1_import_rejects_duplicate_json_fields():
    with pytest.raises(ValueError, match="duplicate fields"):
        decode(b'{"profile":"editor-postgres-phase1","profile":"studio-v1"}')


def _action():
    return f"act_{uuid4().hex}"


def _open_phase1(phase1, **changes):
    _schema, replay, _ = phase1
    opened = next(event for event in replay["events"] if event["kind"] == "session_opened")
    args = {"action_id": _action(), "required_protection": opened["protection"],
            "required_capabilities": replay["required_capabilities"]}
    return editor.open_phase1(**(args | changes))


def _phase1_failure(phase1, failure, operation, code):
    schema, replay, _ = phase1
    event = failure.value.event
    Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/failed"}).validate(event)
    expected = next((row["failure"] for row in replay["events"] if row.get("failure", {}).get("code") == code),
                    {"code": "gateway_error", "next_step": "check_gateway"})
    assert event["operation"] == operation and event["failure"] == expected
    if event["link"]["session_id"] is None or code == "session_closed" or operation == "close":
        assert event["receipt"] is None
    return event


@pytest.fixture
def phase1_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("PSEUDOGATE_CONNECTION", raising=False)
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\nvalue_hints: false\nrefresh_minutes: 0\nmax_rows: 1\n")
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(config))
    return config


def test_phase1_profile_discovery_is_separate_from_legacy(phase1):
    # The approved installed binding negotiates the complete profile without changing editor-v1.
    _, replay, _ = phase1
    v1 = json.loads((FIXTURES / "editor-v1-studio.json").read_bytes())["gateway"]
    assert editor.CAPABILITIES == tuple(v1["capabilities"])
    assert editor.PHASE1_PROFILE == replay["profile"]
    assert editor.PHASE1_PROFILE_VERSION == replay["profile_version"]
    assert editor.PHASE1_ENGINE == replay["engine"]
    assert set(editor.PHASE1_CAPABILITIES) == set(replay["required_capabilities"])


@pytest.mark.parametrize("changes", [
    {"profile": "studio-v1"}, {"profile_version": 2}, {"editor_api_version": 2}, {"engine": "duckdb"},
    {"profile_version": True}, {"required_capabilities": ("editor_initiated_cancel",)},
    {"required_capabilities": ("flow_graph",)}, {"required_capabilities": ("local_page",)},
])
def test_phase1_rejects_incompatible_profile_before_accessing_source(phase1, phase1_config, changes):
    # The pinned profile forbids substituting an engine, version or separate capability contract.
    with pytest.raises(editor.Phase1Failure) as failure, _open_phase1(phase1, **changes):
        pytest.fail("incompatible request opened a session")
    _phase1_failure(phase1, failure, "negotiate", "incompatible_profile")


@pytest.mark.parametrize(("source", "code"), [(None, "source_unavailable"), ("demo", "incompatible_profile")])
def test_phase1_never_substitutes_a_source(phase1, phase1_config, monkeypatch, source, code):
    # The approved PostgreSQL-only runtime must not fall back to either existing DuckDB route.
    if source is not None:
        monkeypatch.setenv("PSEUDOGATE_SOURCE", source)
    with pytest.raises(editor.Phase1Failure) as failure, _open_phase1(phase1):
        pytest.fail("unavailable or different source opened a session")
    _phase1_failure(phase1, failure, "open", code)


@pytest.mark.parametrize("policy", [
    "audit_log: private-shop-audit.jsonl", "public: [customers.email]", "phi: safe_harbor", "detect: values",
])
def test_phase1_does_not_lower_or_silently_replace_unsupported_protection(phase1, phase1_config, monkeypatch, policy):
    # Do not connect at all for a profile whose required safety cannot be asserted in this slice.
    monkeypatch.setenv("PSEUDOGATE_SOURCE", f"host='{phase1_config.parent}' dbname=shop connect_timeout=2")
    phase1_config.write_text(f"{policy}\n" if policy.startswith("detect:") else f"detect: names\n{policy}\n")
    with pytest.raises(editor.Phase1Failure) as failure, _open_phase1(phase1):
        pytest.fail("unsupported policy opened a session")
    _phase1_failure(phase1, failure, "open", "protection_unavailable")
    assert not phase1_config.with_name("private-shop-audit.jsonl").exists()


@pytest.fixture
def phase1_postgres(postgres_demo, phase1_config, monkeypatch):
    from psycopg.conninfo import make_conninfo

    app_name = f"editor_phase1_{uuid4().hex}"
    source = make_conninfo(postgres_demo, application_name=app_name, connect_timeout=3)
    monkeypatch.setenv("PSEUDOGATE_SOURCE", source)
    return source, app_name


def _until(observe, description):
    deadline = time.monotonic() + 5
    wait = Event()
    while time.monotonic() < deadline:
        if result := observe():
            return result
        wait.wait(0.01)
    pytest.fail(description)


def _connections(watch, app_name):
    return watch.execute(
        "SELECT pid, state, xact_start IS NULL FROM pg_stat_activity WHERE application_name = %s", [app_name],
    ).fetchall()


def test_phase1_source_and_protection_refusal_are_safe_and_can_reopen(phase1, phase1_postgres, monkeypatch, caplog):
    # Observe actual source failure and the configured-key floor, then check close and reopen on PostgreSQL.
    import psycopg
    from psycopg.conninfo import make_conninfo

    source, app_name = phase1_postgres
    missing_db = "shop_intentionally_unavailable"
    with monkeypatch.context() as env:
        env.setenv("PSEUDOGATE_SOURCE", make_conninfo(source, dbname=missing_db))
        with pytest.raises(editor.Phase1Failure) as failure, _open_phase1(phase1):
            pytest.fail("missing database opened a session")
        unavailable = _phase1_failure(phase1, failure, "open", "source_unavailable")
        assert unavailable["link"]["session_id"] is None
        assert missing_db not in str(unavailable) + str(failure.value) + caplog.text
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as watch:
        with monkeypatch.context() as env:
            env.delenv("PSEUDOGATE_TOKEN_KEY")
            with pytest.raises(editor.Phase1Failure) as failure, _open_phase1(phase1):
                pytest.fail("generated key satisfied the configured-key requirement")
            denied = _phase1_failure(phase1, failure, "open", "protection_unavailable")
            assert denied["link"]["session_id"] is None
            _until(lambda: not _connections(watch, app_name), "protection refusal kept a backend open")
        with _open_phase1(phase1) as session:
            schema, replay, _ = phase1
            expected = next(event for event in replay["events"] if event["kind"] == "session_opened")
            opened = session.opened
            assert opened["source"] == expected["source"] and opened["protection"] == expected["protection"]
            Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/session_opened"}).validate(opened)
            session_id = opened["link"]["session_id"]
            assert {"schema": "public", "table": "customers"} in [
                row["table"] for row in session.schema(action_id=_action())["tables"]
            ]
            assert len(_connections(watch, app_name)) == 1
            close_id = _action()
            closed = session.close(action_id=close_id)
            Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/session_closed"}).validate(closed)
            assert closed["link"] == {"session_id": session_id, "turn_id": None, "action_id": close_id, "query_id": None}
            _until(lambda: not _connections(watch, app_name), "explicit close kept a backend open")
            with pytest.raises(editor.Phase1Failure) as failure:
                session.run_query("SELECT COUNT(*) FROM customers", action_id=_action())
            stale = _phase1_failure(phase1, failure, "read", "session_closed")
            assert stale["link"]["session_id"] == session_id and stale["link"]["query_id"] is None
        with _open_phase1(phase1) as reopened:
            assert reopened.opened["link"]["session_id"] != session_id
        _until(lambda: not _connections(watch, app_name), "context exit kept a backend open")
    print("open: PostgreSQL configured-key policy; unknown database and missing key refused; close and reopen separated")


@pytest.mark.parametrize("first", ["catalog", "read"])
def test_phase1_connection_loss_revokes_admission_until_explicit_reopen(phase1, phase1_postgres, monkeypatch, first):
    # The server stays available. A silent replacement under the old session would therefore succeed.
    import psycopg

    _, app_name = phase1_postgres
    sql = "SELECT COUNT(*) FROM customers"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as watch:
        with _open_phase1(phase1) as session:
            session_id = session.opened["link"]["session_id"]
            (pid, _, _), = _connections(watch, app_name)
            assert watch.execute("SELECT pg_terminate_backend(%s, 5000)", [pid]).fetchone() == (True,)
            with pytest.raises(editor.Phase1Failure) as lost:
                if first == "catalog":
                    session.schema(action_id=_action())
                else:
                    session.run_query(sql, action_id=_action())
            _phase1_failure(phase1, lost, first, "source_unavailable")
            with pytest.raises(editor.Phase1Failure) as stale:
                session.run_query(sql, action_id=_action())
            event = _phase1_failure(phase1, stale, "read", "session_closed")
            assert event["link"]["session_id"] == session_id and event["link"]["query_id"] is None
            assert _connections(watch, app_name) == []
        with monkeypatch.context() as env:
            env.delenv("PSEUDOGATE_TOKEN_KEY")
            with pytest.raises(editor.Phase1Failure) as refused, _open_phase1(phase1):
                pytest.fail("reopen skipped the protection check")
            _phase1_failure(phase1, refused, "open", "protection_unavailable")
        with _open_phase1(phase1) as fresh:
            assert fresh.opened["link"]["session_id"] != session_id
            assert f"| {CUSTOMER_COUNT} |" in fresh.run_query(sql, action_id=_action())["reply"]["text"]
            (new_pid, _, _), = _connections(watch, app_name)
            assert new_pid != pid
        _until(lambda: not _connections(watch, app_name), "reopened source kept a backend after close")
    print(f"source loss on {first}: backend {pid} ended; explicit reopen admitted backend {new_pid}")


def test_phase1_cleanup_preserves_refusal_and_keeps_failed_close_owned(phase1, phase1_postgres, phase1_config, monkeypatch):
    # Failed worker drain must not invent a different admission error or orphan the PostgreSQL connection.
    import psycopg

    phase1_config.write_text(phase1_config.read_text().replace("refresh_minutes: 0", "refresh_minutes: 1"))
    _, app_name = phase1_postgres

    def fail_cleanup(*args):
        raise RuntimeError("synthetic cleanup failure")

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as watch:
        with monkeypatch.context() as fault:
            fault.delenv("PSEUDOGATE_TOKEN_KEY")
            fault.setattr(Refresh, "join", fail_cleanup)
            with pytest.raises(editor.Phase1Failure) as refused, _open_phase1(phase1):
                pytest.fail("unverified key opened a session")
            _phase1_failure(phase1, refused, "open", "protection_unavailable")
            _until(lambda: not _connections(watch, app_name), "failed drain orphaned an unadmitted connection")
        with _open_phase1(phase1) as session:
            with monkeypatch.context() as fault:
                fault.setattr(PostgresBackend, "close", fail_cleanup)
                with pytest.raises(editor.Phase1Failure) as failed_close:
                    session.close(action_id=_action())
                _phase1_failure(phase1, failed_close, "close", "gateway_error")
                assert len(_connections(watch, app_name)) == 1
            with pytest.raises(editor.Phase1Failure) as stale:
                session.schema(action_id=_action())
            _phase1_failure(phase1, stale, "catalog", "session_closed")
            assert session.close(action_id=_action())["kind"] == "session_closed"
        _until(lambda: not _connections(watch, app_name), "could not finish a previously failed close")


def test_phase1_reads_protected_rows_and_recovers_without_exposing_refused_input(phase1, phase1_postgres, caplog, monkeypatch):
    # A SELECT reaches PostgreSQL; the unsupported write must not reach the execution boundary.
    dispatched = []
    transactions = 0
    real_execute = PostgresBackend.execute
    real_cursor = PostgresBackend._transaction_cursor

    def observe(backend, query, *args, **kwargs):
        dispatched.append(query.sql)
        return real_execute(backend, query, *args, **kwargs)

    def observe_transaction(backend, *args, **kwargs):
        nonlocal transactions
        transactions += 1
        return real_cursor(backend, *args, **kwargs)

    monkeypatch.setattr(PostgresBackend, "execute", observe)
    monkeypatch.setattr(PostgresBackend, "_transaction_cursor", observe_transaction)
    with _open_phase1(phase1) as session:
        turn_id = f"trn_{uuid4().hex}"
        controls = [
            (session.describe_table, "not_a_table_private_shop", "unknown_table"),
            (session.run_query, "SELECT * FROM not_a_table_private_shop", "unknown_table"),
            (session.run_query, "SELEC 'private_shop_literal'", "invalid_sql"),
            (session.run_query, "SELECT 'private_shop_literal", "invalid_sql"),
            (session.run_query, "VACUUM 'private_shop_literal'", "read_only"),
            (session.run_query, "DELETE FROM customers WHERE id = 1", "read_only"),
            (session.run_query, "SELECT CAST('private_shop_literal' AS INTEGER)", "gateway_error"),
        ]
        query_ids = set()
        for call, argument, code in controls:
            action_id = _action()
            dispatched.clear()
            with caplog.at_level("INFO"), pytest.raises(editor.Phase1Failure) as failure:
                call(argument, action_id=action_id, turn_id=turn_id)
            assert len(dispatched) == (1 if code == "gateway_error" else 0)
            event = _phase1_failure(phase1, failure, "read", code)
            assert event["link"]["action_id"] == action_id and event["link"]["turn_id"] == turn_id
            assert event["link"]["query_id"] not in query_ids and event["link"]["query_id"] is not None
            query_ids.add(event["link"]["query_id"])
            for marker in ("private_shop_literal", "not_a_table_private_shop"):
                assert marker not in str(event) + str(failure.value) + caplog.text
        reply = session.run_query("SELECT id, email FROM customers ORDER BY id", action_id=_action())
        assert "| 1 | EMAIL_" in reply["reply"]["text"] and "Showing the first 1 rows" in reply["reply"]["text"]
        assert "ana.farah@example.com" not in reply["reply"]["text"]
        transactions = 0
        count = session.run_query("SELECT COUNT(*) AS customers FROM customers", action_id=_action())
        assert f"| {CUSTOMER_COUNT} |" in count["reply"]["text"] and transactions == 1
        sample = session.describe_table("customers", action_id=_action())
        assert "Sample rows" in sample["reply"]["text"] and transactions == 2
    print("read: parser diagnostics withheld, writes not dispatched, corrected reads protected and bounded")


def test_phase1_concurrent_parser_refusals_do_not_expose_either_query(phase1, phase1_postgres, caplog, monkeypatch):
    # Hold one trusted call inside its parser scope. On the broken implementation, its
    # teardown shifts the second call's filter out of the logger's current iteration.
    first, second, legacy = "shop_first_private_literal", "shop_second_private_literal", "shop_legacy_literal"
    first_parsed, finish_first, second_emitting, finish_second = Event(), Event(), Event(), Event()
    real_parse = sqlglot.parse
    logger = logging.getLogger("sqlglot")

    def pause_after_parse(sql, *args, **kwargs):
        parsed = real_parse(sql, *args, **kwargs)
        if first in sql:
            first_parsed.set()
            assert finish_first.wait(5)
        return parsed

    def pause_during_emission(record):
        if second in record.getMessage():
            second_emitting.set()
            assert finish_second.wait(5)
        return True

    def refuse(session, marker):
        with pytest.raises(editor.Phase1Failure) as failure:
            session.run_query(f"VACUUM '{marker}'", action_id=_action())
        _phase1_failure(phase1, failure, "read", "read_only")

    monkeypatch.setattr(sqlglot, "parse", pause_after_parse)
    with (
        _open_phase1(phase1) as one, _open_phase1(phase1) as two, editor.open_gateway() as old,
        ThreadPoolExecutor(max_workers=2) as pool, caplog.at_level("WARNING", logger="sqlglot"),
    ):
        first_call = pool.submit(refuse, one, first)
        try:
            assert first_parsed.wait(5)
            logger.addFilter(pause_during_emission)
            assert not old.run_query(f"VACUUM '{legacy}'")["ok"]
            second_call = pool.submit(refuse, two, second)
            second_call.add_done_callback(lambda _: second_emitting.set())
            assert second_emitting.wait(5)
            finish_first.set()
            first_call.result(timeout=5)
            finish_second.set()
            second_call.result(timeout=5)
        finally:
            finish_first.set()
            finish_second.set()
            logger.removeFilter(pause_during_emission)
    assert legacy in caplog.text and first not in caplog.text and second not in caplog.text


@pytest.fixture
def phase1_text_protection(phase1_config, detector, monkeypatch):
    monkeypatch.setattr(cli, "Detector", lambda: detector)
    phase1_config.write_text(phase1_config.read_text() + "clean_free_text: true\n")
    return {"mode": "standard", "detection": "names", "token_scope": "configured_key",
            "text_cleaning": {"detector": "model", "scope": "all_returned_text"},
            "owner_exemptions": {"state": "available", "value": []}}


@pytest.mark.parametrize(("method", "sql"), [
    ("clean_text", "SELECT 'stock at noon' AS status"),
    ("clean", "SELECT note FROM support_notes ORDER BY id"),
])
def test_phase1_withholds_the_entire_reply_when_cleaning_fails(
    phase1, phase1_postgres, phase1_text_protection, monkeypatch, caplog, method, sql,
):
    # An unavailable cleaner withholds the reply both before execution and after the PostgreSQL read.
    def failed_clean(*args, **kwargs):
        raise RuntimeError("private_shop_detector_detail")

    with _open_phase1(phase1, required_protection=phase1_text_protection) as session:
        with monkeypatch.context() as fault:
            fault.setattr(Cleaner, method, failed_clean)
            with pytest.raises(editor.Phase1Failure) as failure:
                session.run_query(sql, action_id=_action())
            event = _phase1_failure(phase1, failure, "read", "protection_unavailable")
            assert "private_shop_detector_detail" not in str(event) + str(failure.value) + caplog.text
        text = session.run_query(sql, action_id=_action())["reply"]["text"]
        if method == "clean_text":
            assert "| stock at noon |" in text
        else:
            email = "kenji.bauer@example.com"
            assert f"about a late parcel. Send the update to {expected_token('EMAIL', email)}." in text
            assert email not in text
    print(f"withholding: the {method} failure returned no rows or diagnostic detail; explicit protected retry succeeded")


def test_phase1_omits_catalog_notes_and_cleans_notes_in_protected_sample(phase1, phase1_postgres, phase1_text_protection):
    # The approved catalog envelope has no notes. The sampled reply still applies the owner text policy.
    import psycopg

    email = "ana.farah@example.com"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
        owner.execute(f"COMMENT ON TABLE customers IS 'Shop help: {email}'")
        try:
            with _open_phase1(phase1, required_protection=phase1_text_protection) as session:
                catalog = session.schema(action_id=_action())
                assert "Shop help:" not in json.dumps(catalog) and email not in json.dumps(catalog)
                sample = session.describe_table("customers", action_id=_action())["reply"]["text"]
                assert "Shop help: EMAIL_" in sample and email not in sample
        finally:
            owner.execute("COMMENT ON TABLE customers IS NULL")


@pytest.mark.parametrize(("cancel", "code"), [(False, "timeout"), (True, "cancelled")])
def test_phase1_postgres_stop_waits_for_database_before_reporting_recovery(
    phase1, phase1_postgres, phase1_config, cancel, code,
):
    # A still-held lock makes normal completion impossible. Check the server, not just the client's code.
    import psycopg

    _source, app_name = phase1_postgres
    seconds = 10 if cancel else 2
    phase1_config.write_text(phase1_config.read_text() + f"query_timeout: {seconds}\n")
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as watch, psycopg.connect(POSTGRES_DSN) as blocker:
        with _open_phase1(phase1) as session, ThreadPoolExecutor(max_workers=1) as worker:
            (pid, _, _), = _connections(watch, app_name)
            blocker.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
            try:
                pending = worker.submit(session.run_query, "SELECT COUNT(*) AS orders FROM orders", action_id=_action())
                # Psycopg can bind low PIDs as smallint; pg_blocking_pids returns integer[].
                _until(lambda: watch.execute(
                    "SELECT pg_blocking_pids(%s) = ARRAY[%s::integer]", [pid, blocker.info.backend_pid],
                ).fetchone()[0], "never observed the Gateway statement blocked by the test lock")
                if cancel:
                    assert watch.execute("SELECT pg_cancel_backend(%s)", [pid]).fetchone() == (True,)
                with pytest.raises(editor.Phase1Failure) as failure:
                    pending.result(timeout=seconds + 2)
                _phase1_failure(phase1, failure, "read", code)
                assert watch.execute(
                    "SELECT granted FROM pg_locks WHERE pid = %s AND relation = 'orders'::regclass "
                    "AND mode = 'AccessExclusiveLock'", [blocker.info.backend_pid],
                ).fetchone() == (True,)
                assert _connections(watch, app_name) == [(pid, "idle", True)]
            finally:
                blocker.rollback()
            reply = session.run_query("SELECT COUNT(*) AS orders FROM orders", action_id=_action())
            assert f"| {ORDER_COUNT} |" in reply["reply"]["text"]
            assert _connections(watch, app_name) == [(pid, "idle", True)]
        _until(lambda: not _connections(watch, app_name), "stopped session left a backend after close")
    print(f"{code}: observed lock wait, stopped while lock remained held, idle without a transaction, same backend retried, closed")


def test_phase1_does_not_call_an_unconfirmed_57014_cancellation(phase1, phase1_postgres, phase1_config):
    # A stored routine may report the same SQLSTATE and wording without a PostgreSQL interrupt.
    import psycopg

    phase1_config.write_text(phase1_config.read_text() + "allow_functions: [shop_interruption]\n")
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
        owner.execute("""CREATE FUNCTION public.shop_interruption() RETURNS integer LANGUAGE plpgsql AS $$
            BEGIN RAISE SQLSTATE '57014' USING MESSAGE = 'canceling statement due to user request'; END $$""")
        try:
            with _open_phase1(phase1) as session:
                with pytest.raises(editor.Phase1Failure) as failure:
                    session.run_query("SELECT shop_interruption()", action_id=_action())
                _phase1_failure(phase1, failure, "read", "gateway_error")
        finally:
            owner.execute("DROP FUNCTION public.shop_interruption()")
    print("unconfirmed 57014: a routine's lookalike error did not claim cancellation")


def _audit_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_phase1_runtime_events_match_pin_and_audit_is_row_free(phase1, phase1_postgres, tmp_path):
    # STUD-62: the inspector joins an observed read, not a reconstructed reply or a timestamp.
    audit = tmp_path / "receipts.jsonl"
    turn = f"trn_{uuid4().hex}"
    with _open_phase1(phase1, receipt_log=audit) as session:
        catalog = session.schema(action_id=_action(), turn_id=turn)
        read_action = _action()
        read = session.run_query("SELECT email FROM customers ORDER BY id", action_id=read_action, turn_id=turn)
        empty = session.run_query("SELECT email FROM customers WHERE id = -31", action_id=_action())
        assert _audit_rows(audit)[1] == {"kind": "protected_read", "link": read["link"], "receipt": read["receipt"]}
        closed = session.close(action_id=_action())
        events = [session.opened, catalog, read, empty, closed]
    schema, profile, _ = phase1
    check_replay(schema, {**profile, "events": events})
    assert all(event["link"]["session_id"] == session.opened["link"]["session_id"] for event in events)
    assert catalog["link"]["query_id"] is None and catalog["link"]["turn_id"] == turn
    customers = next(table for table in catalog["tables"] if table["table"]["table"] == "customers")
    assert {"name": "email", "type": "character varying", "protection": "token"} in customers["columns"]
    assert catalog["receipt"]["kind"] == "metadata"
    assert catalog["receipt"]["executed_sql"] == {"state": "unavailable", "reason": "not_applicable"}
    assert read["link"]["action_id"] == read_action and read["link"]["turn_id"] == turn
    r = read["receipt"]
    table = {"schema": "public", "table": "customers"}
    assert r["accessed_tables"] == {"state": "available", "value": [table]}
    assert r["accessed_columns"] == {"state": "available", "value": [
        {"table": table, "column": name} for name in ("id", "email")
    ]}
    assert r["protections"] == {"state": "available", "value": [{"table": table, "column": "email", "method": "token"}]}
    assert r["row_count"] == {"state": "available", "value": 1}
    assert r["truncated"] == {"state": "available", "value": True}
    assert type(r["elapsed_ms"]["value"]) is int and r["elapsed_ms"]["value"] >= 0
    assert all(r[key] == {"state": "unavailable", "reason": "unsupported"} for key in ("bytes_scanned", "cost"))
    token = expected_token("EMAIL", "ana.farah@example.com")
    assert token in read["reply"]["text"]
    assert empty["receipt"]["row_count"] == {"state": "available", "value": 0}
    assert empty["receipt"]["truncated"] == {"state": "available", "value": False}
    persisted = _audit_rows(audit)
    assert len(persisted) == 3
    assert all(set(row) == {"kind", "link", "receipt"} for row in persisted)
    assert token not in audit.read_text() and "ana.farah@example.com" not in audit.read_text()
    print(json.dumps({"events": events, "audit": persisted}, sort_keys=True))


def test_phase1_reports_the_person_column_its_group_count_reads(phase1, phase1_postgres, monkeypatch):
    # The engine's hidden count is an actual read, even when the requested SQL names no columns.
    build_gateway = cli.build_gateway

    def with_groups(*args, **kwargs):
        gateway = build_gateway(*args, **kwargs)
        gateway.groups_only = {"public.customers": Rule("id", 2)}
        return gateway

    monkeypatch.setattr(cli, "build_gateway", with_groups)
    with _open_phase1(phase1) as session:
        read = session.run_query("SELECT count(*) AS customers FROM customers", action_id=_action())
    assert read["receipt"]["accessed_columns"] == {"state": "available", "value": [
        {"table": {"schema": "public", "table": "customers"}, "column": "id"},
    ]}
    assert f"| {CUSTOMER_COUNT} |" in read["reply"]["text"]


def test_phase1_receipt_reports_expanded_primary_key_grouping(phase1, phase1_postgres, tmp_path):
    audit = tmp_path / "receipts.jsonl"
    with _open_phase1(phase1, receipt_log=audit) as session:
        read = session.run_query(
            "SELECT id, email FROM customers WHERE id = 1 GROUP BY id ORDER BY id", action_id=_action(),
        )
    receipt = read["receipt"]
    persisted, = _audit_rows(audit)
    assert persisted == {"kind": "protected_read", "link": read["link"], "receipt": receipt}
    assert expected_token("EMAIL", "ana.farah@example.com") in read["reply"]["text"]
    assert receipt["row_count"] == {"state": "available", "value": 1}
    requested = receipt["requested_sql"]["value"]
    executed, = receipt["executed_sql"]["value"]
    print(f"Requested: {requested}\nReturned: {executed}\nPersisted: {persisted['receipt']['executed_sql']['value'][0]}")
    assert requested.split(" GROUP BY ")[1].split(" ORDER BY ")[0] == "?"
    assert executed.split(" GROUP BY ")[1].split(" ORDER BY ")[0] == "? , ? . ?"
    assert "email" not in executed and "customers" not in executed


_CANARY = "CANARY_R7X42"


@pytest.mark.parametrize(("sql", "code"), [
    (f"SELECT '{_CANARY}'", None),
    (f"SELECT 'it''s {_CANARY}'", None),
    (rf"SELECT E'canary\\{_CANARY}'", None),
    (f"SELECT $tag${_CANARY}$tag$", None),
    (f"SELECT 1 -- {_CANARY}", None),
    (f"SELECT 1 /* {_CANARY} */", None),
    (f"SELECT '{_CANARY}", "invalid_sql"),
    (f'SELECT "{_CANARY}"', "gateway_error"),
], ids=["quoted", "escaped", "backslash", "dollar", "line-comment", "block-comment", "malformed", "identifier"])
def test_phase1_corpus_requested_and_executed_sql(phase1, phase1_postgres, tmp_path, caplog, sql, code):
    # VEIL-710: exercise both SQL fields on the real receipt path, including unexecutable inputs.
    audit = tmp_path / "receipts.jsonl"
    with _open_phase1(phase1, receipt_log=audit) as session, caplog.at_level("INFO"):
        if code is None:
            event = session.run_query(sql, action_id=_action())
        else:
            with pytest.raises(editor.Phase1Failure) as failure:
                session.run_query(sql, action_id=_action())
            event = _phase1_failure(phase1, failure, "read", code)
            assert _CANARY not in str(failure.value) + json.dumps(event)
            assert failure.value.__context__ is None
    row, = _audit_rows(audit)
    assert row["link"] == event["link"] and row["receipt"] == event["receipt"]
    assert _CANARY not in audit.read_text() + caplog.text
    receipt = row["receipt"]
    if code is None:
        assert receipt["requested_sql"]["value"].startswith("SQL shape: SELECT ")
        statement, = receipt["executed_sql"]["value"]
        assert statement.startswith("SQL shape: SELECT ")
    else:
        assert receipt["executed_sql"]["state"] == "unavailable"
        assert receipt["row_count"] == {"state": "unavailable", "reason": "not_applicable"}


def test_phase1_corpus_untrusted_action_and_refusal_are_not_persisted(phase1, phase1_postgres, tmp_path, caplog, monkeypatch):
    # VEIL-710: identifier-like client data and refusal text were durable in legacy audit.
    audit = tmp_path / "receipts.jsonl"
    with _open_phase1(phase1, receipt_log=audit) as session, caplog.at_level("INFO"):
        with pytest.raises(ValueError, match="opaque action") as invalid:
            session.run_query("SELECT 1", action_id=_CANARY)
        with pytest.raises(ValueError, match="opaque action") as invalid_turn:
            session.run_query("SELECT 1", action_id=_action(), turn_id=_CANARY)
        assert audit.read_bytes() == b""
        dispatched = []
        execute = PostgresBackend.execute

        def observe(backend, query, *args, **kwargs):
            dispatched.append(query)
            return execute(backend, query, *args, **kwargs)

        monkeypatch.setattr(PostgresBackend, "execute", observe)
        with pytest.raises(editor.Phase1Failure) as refused:
            session.run_query(f"VACUUM '{_CANARY}'", action_id=_action())
        event = _phase1_failure(phase1, refused, "read", "read_only")
        assert dispatched == []
        assert refused.value.__context__ is None
    row, = _audit_rows(audit)
    assert row["link"] == event["link"] and row["failure"] == event["failure"]
    assert row["receipt"]["outcome"] == "refused"
    assert row["receipt"]["executed_sql"] == {"state": "unavailable", "reason": "not_applicable"}
    assert row["receipt"]["accessed_tables"] == {"state": "available", "value": []}
    assert _CANARY not in audit.read_text() + caplog.text + str(refused.value) + str(invalid.value) + str(invalid_turn.value)
    print("Refused write: no backend dispatch, fixed error, redacted JSONL, and no echo of invalid IDs.")


def test_phase1_overlap_preserves_each_action_and_query_receipt(phase1, phase1_postgres, tmp_path, monkeypatch):
    # STUD-62: independent calls share the receipt destination without sharing a link or measurements.
    from threading import Barrier

    both = Barrier(2, timeout=5)
    execute = PostgresBackend.execute

    def overlap(backend, query, *args, **kwargs):
        both.wait()
        return execute(backend, query, *args, **kwargs)

    monkeypatch.setattr(PostgresBackend, "execute", overlap)
    audit = tmp_path / "receipts.jsonl"
    with (_open_phase1(phase1, receipt_log=audit) as one, _open_phase1(phase1, receipt_log=audit) as two,
          ThreadPoolExecutor(max_workers=2) as pool):
        calls = [(one, "SELECT email FROM customers ORDER BY id", _action(), 1),
                 (two, "SELECT id FROM orders WHERE id = -31", _action(), 0)]
        futures = [pool.submit(session.run_query, sql, action_id=action) for session, sql, action, _ in calls]
        records = [future.result(timeout=10) for future in futures]
    persisted = {row["link"]["action_id"]: row for row in _audit_rows(audit)}
    assert len(persisted) == 2 and len({event["link"]["query_id"] for event in records}) == 2
    for (session, _, action, count), event in zip(calls, records):
        assert event["link"]["session_id"] == session.opened["link"]["session_id"]
        assert event["link"]["action_id"] == action
        assert persisted[action]["link"] == event["link"] and persisted[action]["receipt"] == event["receipt"]
        assert event["receipt"]["row_count"] == {"state": "available", "value": count}
    print(json.dumps({"overlap": list(persisted.values())}, sort_keys=True))


@pytest.mark.parametrize("fault", ["missing", "unsafe_metadata", "write"])
def test_phase1_withholds_exposure_when_a_safe_receipt_cannot_be_completed(
    phase1, phase1_postgres, tmp_path, monkeypatch, caplog, fault,
):
    # STUD-62: after successful PostgreSQL execution, the safe persistence boundary still gates the reply.
    from pseudogate import _editor_receipt

    audit = tmp_path / "receipts.jsonl"
    token = expected_token("EMAIL", "ana.farah@example.com")
    observed = []
    execute = PostgresBackend.execute

    def observe(backend, query, *args, **kwargs):
        result = execute(backend, query, *args, **kwargs)
        observed.extend(result.rows)
        if fault == "unsafe_metadata":
            query.tables[0].name = 'shop ' + token
        return result

    def bad_write(*args):
        raise OSError(_CANARY)

    monkeypatch.setattr(PostgresBackend, "execute", observe)
    with _open_phase1(phase1, receipt_log=audit) as session:
        if fault == "missing":
            monkeypatch.setattr(_editor_receipt, "make_receipt", lambda *args, **kwargs: None)
        elif fault == "write":
            monkeypatch.setattr(_editor_receipt.ReceiptLog, "_append", bad_write)
        with pytest.raises(editor.Phase1Failure) as failure:
            session.run_query("SELECT email FROM customers ORDER BY id", action_id=_action())
        event = _phase1_failure(phase1, failure, "read", "gateway_error")
    assert observed == [(token,)]
    assert event["receipt"] is None and "reply" not in event and failure.value.__context__ is None
    assert audit.read_bytes() == b""
    assert all(value not in json.dumps(event) + str(failure.value) + caplog.text for value in (_CANARY, token))
    print(f"{fault}: protected row observed inside the backend; no result, receipt, or unsafe diagnostic delivered.")


def test_phase1_selects_exact_catalog_identity_and_reports_only_known_access(
    phase1, phase1_postgres, phase1_config, phase1_text_protection, tmp_path,
):
    # The pinned profile distinguishes two tables with one dotted label and keeps quoted case.
    import psycopg

    phase1_config.write_text(phase1_config.read_text() + 'schemas: [public, retail, retail.daily]\n')
    first = {"schema": "retail.daily", "table": "Sales"}
    second = {"schema": "retail", "table": "daily.Sales"}
    email = "ana.farah@example.com"
    token = expected_token("EMAIL", email)
    audit = tmp_path / "receipts.jsonl"
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
        owner.execute('CREATE SCHEMA "retail.daily"; CREATE SCHEMA retail')
        try:
            owner.execute('CREATE TABLE "retail.daily"."Sales" ("Code" integer, code integer, notes text[])')
            owner.execute('CREATE TABLE retail."daily.Sales" (code integer)')
            owner.execute('INSERT INTO "retail.daily"."Sales" VALUES (17, 33, %s)', [[f"Send the update to {email}."]])
            owner.execute('INSERT INTO retail."daily.Sales" VALUES (42)')
            owner.execute('GRANT USAGE ON SCHEMA "retail.daily", retail TO pseudogate_reader')
            owner.execute('GRANT SELECT ON "retail.daily"."Sales", retail."daily.Sales" TO pseudogate_reader')
            with _open_phase1(phase1, required_protection=phase1_text_protection, receipt_log=audit) as session:
                catalog = session.schema(action_id=_action())
                tables = [t for t in catalog["tables"] if t["table"] in (first, second)]
                assert [t["table"] for t in tables] == [second, first]
                assert {"name": "notes", "type": "ARRAY", "protection": "clean"} in tables[1]["columns"]
                with pytest.raises(editor.Phase1Failure) as ambiguous:
                    session.describe_table("retail.daily.Sales", action_id=_action())
                refusal = _phase1_failure(phase1, ambiguous, "read", "unknown_table")
                assert refusal["receipt"]["executed_sql"] == {"state": "unavailable", "reason": "not_applicable"}
                samples = [session.describe_table(table, action_id=_action()) for table in (first, second)]
                assert "| 17 | 33 |" in samples[0]["reply"]["text"]
                assert "| 42 |" in samples[1]["reply"]["text"]
                assert token in samples[0]["reply"]["text"] and email not in samples[0]["reply"]["text"]
                for event, table in zip(samples, (first, second), strict=True):
                    assert event["receipt"]["accessed_tables"] == {"state": "available", "value": [table]}
                quoted = session.run_query('SELECT "Code" FROM "retail.daily"."Sales"', action_id=_action())
                assert quoted["receipt"]["accessed_columns"] == {
                    "state": "available", "value": [{"table": first, "column": "Code"}],
                }
                scoped = session.run_query('WITH unused AS (SELECT code FROM retail."daily.Sales") '
                                           'SELECT "Code" FROM "retail.daily"."Sales"', action_id=_action())
                distinct_alias = session.run_query(
                    'SELECT DISTINCT ON (code) "Code" AS code FROM "retail.daily"."Sales"', action_id=_action(),
                )
                for event in (scoped, distinct_alias):
                    assert "| 17 |" in event["reply"]["text"]
                    for key in ("accessed_tables", "accessed_columns", "protections"):
                        assert event["receipt"][key] == {"state": "unavailable", "reason": "not_reported"}
                    assert event["receipt"]["executed_sql"]["state"] == "available"
                closed = session.close(action_id=_action())
            persisted = _audit_rows(audit)
            events = [catalog, refusal, *samples, quoted, scoped, distinct_alias]
            schema, profile, _ = phase1
            check_replay(schema, {**profile, "events": [session.opened, *events, closed]})
            assert [(row["link"], row["receipt"]) for row in persisted] == [
                (event["link"], event["receipt"]) for event in events
            ]
            assert email not in audit.read_text() and token not in audit.read_text()
            print(json.dumps({"catalog": tables, "events": events, "audit": persisted}, sort_keys=True))
        finally:
            owner.execute('DROP SCHEMA "retail.daily" CASCADE; DROP SCHEMA retail CASCADE')


@pytest.mark.parametrize("write_fault", ["os_error", "short_write"])
def test_phase1_failed_append_cannot_commit_later_and_close_releases_the_file(
    phase1, phase1_postgres, tmp_path, monkeypatch, write_fault,
):
    # A real descriptor write fails or writes a prefix. Neither may reappear after a later successful action.
    import errno
    import os

    audit = tmp_path / "receipts.jsonl"
    sql = "SELECT email FROM customers ORDER BY id"
    write = os.write
    descriptor = None
    broken_action = _action()
    recovered_action = _action()
    with _open_phase1(phase1, receipt_log=audit) as session:
        readonly = os.open(audit, os.O_RDONLY)
        inode = os.fstat(readonly).st_ino

        def fail_first_write(fd, data):
            nonlocal descriptor
            if descriptor is None and os.fstat(fd).st_ino == inode:
                descriptor = fd
                if write_fault == "os_error":
                    return write(readonly, data)
                return write(fd, data[:len(data) // 2])
            return write(fd, data)

        try:
            with monkeypatch.context() as fault:
                fault.setattr(os, "write", fail_first_write)
                with pytest.raises(editor.Phase1Failure) as denied:
                    session.run_query(sql, action_id=broken_action)
            event = _phase1_failure(phase1, denied, "read", "gateway_error")
            assert descriptor is not None and audit.read_bytes() == b""
            assert event["link"]["action_id"] == broken_action and event["receipt"] is None and "reply" not in event
            recovered = session.run_query(sql, action_id=recovered_action)
            assert "EMAIL_" in recovered["reply"]["text"]
            assert session.close(action_id=_action())["kind"] == "session_closed"
            with pytest.raises(OSError) as descriptor_state:
                os.fstat(descriptor)
            assert descriptor_state.value.errno == errno.EBADF
        finally:
            os.close(readonly)
    row, = _audit_rows(audit)
    assert row["link"]["action_id"] == recovered_action and row["receipt"] == recovered["receipt"]
    assert broken_action not in audit.read_text()
    print(f"{write_fault}: the original action has no persisted success; the new action does; explicit close released the descriptor.")


def test_phase1_follow_up_keeps_june_customers_and_links_both_reads(
    phase1, phase1_config, phase1_postgres, tmp_path,
):
    """A May comparison must keep the June cohort, including customers without May orders."""
    from decimal import Decimal

    from conftest import table_rows

    phase1_config.write_text(phase1_config.read_text().replace("max_rows: 1", "max_rows: 5"))
    audit = tmp_path / "revenue.jsonl"
    june = """
        SELECT c.email, SUM(o.total) AS revenue
        FROM customers c JOIN orders o ON c.id = o.customer_id
        WHERE o.status = 'delivered' AND o.ordered_on >= DATE '2025-06-01'
          AND o.ordered_on < DATE '2025-07-01'
        GROUP BY c.email ORDER BY revenue DESC LIMIT 5
    """
    with _open_phase1(phase1, receipt_log=audit) as session:
        turns = [f"trn_{uuid4().hex}" for _ in range(2)]
        first = session.run_query(june, action_id=_action(), turn_id=turns[0])
        leaders = table_rows(first["reply"]["text"])
        assert [row[1] for row in leaders] == ["223.03", "198.54", "169.41", "143.27", "64.89"]
        labels = [row[0] for row in leaders]
        assert len(set(labels)) == 5 and all(label.startswith("EMAIL_") for label in labels)
        cohort = ", ".join(f"'{label}'" for label in labels)
        may = f"""
            SELECT c.email, COALESCE(SUM(o.total), 0) AS revenue
            FROM customers c LEFT JOIN orders o ON c.id = o.customer_id
              AND o.status = 'delivered' AND o.ordered_on >= DATE '2025-05-01'
              AND o.ordered_on < DATE '2025-06-01'
            WHERE c.email IN ({cohort}) GROUP BY c.email
        """
        second = session.run_query(may, action_id=_action(), turn_id=turns[1])
        previous = table_rows(second["reply"]["text"])
        assert len(previous) == 5 and set(dict(previous)) == set(labels)
        # PostgreSQL can return the integer fallback of COALESCE as "0" with no fractional digits.
        by_label = {label: Decimal(amount) for label, amount in previous}
        assert [by_label[label] for label in labels] == [Decimal("221.18"), 0, 0, 0, 0]
        assert first["link"]["query_id"] != second["link"]["query_id"]
        for event, turn in zip((first, second), turns, strict=True):
            assert event["link"]["session_id"] == session.opened["link"]["session_id"]
            assert event["link"]["turn_id"] == turn
            assert event["receipt"]["truncated"] == {"state": "available", "value": False}
            assert {t["table"] for t in event["receipt"]["accessed_tables"]["value"]} == {"orders", "customers"}
            assert {(c["table"]["table"], c["column"]) for c in event["receipt"]["accessed_columns"]["value"]} == {
                ("customers", "id"), ("customers", "email"), ("orders", "customer_id"),
                ("orders", "status"), ("orders", "ordered_on"), ("orders", "total"),
            }
    assert _audit_rows(audit) == [
        {"kind": "protected_read", "link": e["link"], "receipt": e["receipt"]} for e in (first, second)
    ]
    assert "@example." not in audit.read_text()


def test_phase1_privileged_login_reads_only_as_the_configured_role(
    phase1, phase1_config, postgres_demo, monkeypatch,
):
    import psycopg

    from conftest import READER_ROLE, table_rows

    monkeypatch.setenv("PSEUDOGATE_SOURCE", POSTGRES_DSN)
    with pytest.raises(editor.Phase1Failure) as refused, _open_phase1(phase1):
        pytest.fail("unrestricted administrator session opened")
    _phase1_failure(phase1, refused, "open", "protection_unavailable")
    phase1_config.write_text(phase1_config.read_text() + f"postgres_agent_role: {READER_ROLE}\n")
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as admin:
        admin.execute("CREATE TABLE agent_scope_test (id int, email text)")
        try:
            admin.execute("INSERT INTO agent_scope_test SELECT id, email FROM customers WHERE id IN (1, 2)")
            admin.execute("ALTER TABLE agent_scope_test ENABLE ROW LEVEL SECURITY")
            admin.execute("CREATE POLICY visible ON agent_scope_test USING (id = 2)")
            admin.execute("GRANT SELECT ON agent_scope_test TO pseudogate_reader")
            with _open_phase1(phase1) as session:
                with pytest.raises(editor.Phase1Failure) as refusal:
                    session.run_query("DELETE FROM agent_scope_test", action_id=_action())
                _phase1_failure(phase1, refusal, "read", "read_only")
                event = session.run_query("SELECT id, email FROM agent_scope_test ORDER BY id", action_id=_action())
                row, = table_rows(event["reply"]["text"])
                assert row[0] == "2" and row[1].startswith("EMAIL_")
                assert event["receipt"]["truncated"]["value"] is False
            assert admin.execute("SELECT count(*) FROM agent_scope_test").fetchone() == (2,)
        finally:
            admin.execute("DROP TABLE agent_scope_test")
