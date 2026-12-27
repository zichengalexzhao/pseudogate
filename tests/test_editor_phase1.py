import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import ValidationError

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
