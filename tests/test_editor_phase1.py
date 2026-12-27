import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def phase1():
    return json.loads((FIXTURES / "editor-phase1-postgres.json").read_bytes())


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
    assert hashlib.sha256((FIXTURES / pin["fixture"]).read_bytes()).hexdigest() == pin["sha256"]
    assert (pin["profile"], pin["profile_version"]) == ("editor-postgres-phase1", 1)
    assert (manifest["status"], manifest["wheel"], manifest["qualification"]) == ("unqualified", None, None)


def test_editor_phase1_replay_preserves_typed_receipts_and_links(phase1):
    Draft202012Validator.check_schema(phase1)
    replay, = phase1["examples"]
    Draft202012Validator(phase1).validate(replay)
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
])
def test_editor_phase1_schema_rejects_incompatible_records(phase1, control):
    # The Phase 1 replay must not collapse missing evidence into successful measurements.
    replay, = phase1["examples"]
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
        failure["receipt"] = read["receipt"]
    else:
        failed_read = next(event for event in replay["events"] if event.get("operation") == "read")
        failed_read["receipt"]["outcome"] = "ok"
    with pytest.raises(ValidationError):
        Draft202012Validator(phase1).validate(replay)
