"""Verify and round-trip the shared PostgreSQL editor fixture, without opening a source."""

import argparse
import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("A JSON object contains duplicate fields.")
    return result


def invalid_constant(_value):
    raise ValueError("A JSON value is not finite.")


def decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=invalid_constant)


def encode(replay):
    return (json.dumps(replay, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def load_fixture(fixture, manifest):
    pin = decode(manifest.read_bytes())["contract"]
    raw = fixture.read_bytes()
    if pin["fixture"] != fixture.name or pin["sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError("The supplied fixture does not match its contract pin.")
    schema = decode(raw)
    Draft202012Validator.check_schema(schema)
    replay, = schema["examples"]
    if (pin["profile"], pin["profile_version"]) != (replay["profile"], replay["profile_version"]):
        raise ValueError("The replay does not match the profile named by its contract pin.")
    return schema, replay, pin["sha256"]


def check_replay(schema, replay):
    Draft202012Validator(schema, registry=Registry()).validate(replay)
    active, known, actions, queries = set(), set(), set(), set()
    turns = {}
    for event in replay["events"]:
        link = event["link"]
        session, turn, action, query = (link[field] for field in ("session_id", "turn_id", "action_id", "query_id"))
        if action in actions or (query is not None and query in queries):
            raise ValueError("The replay reuses an action or query ID.")
        actions.add(action)
        if query is not None:
            queries.add(query)
        if event["kind"] == "session_opened":
            if session in known:
                raise ValueError("The replay reopens an existing session ID.")
            known.add(session)
            active.add(session)
        elif session is not None:
            if session not in known:
                raise ValueError("The replay refers to an unknown session.")
            if session not in active and (event.get("failure", {}).get("code") != "session_closed"
                                          or query is not None or event["receipt"] is not None):
                raise ValueError("A closed session cannot admit activity.")
            if event["kind"] == "session_closed":
                active.remove(session)
        if session is not None and turn is not None and turns.setdefault(turn, session) != session:
            raise ValueError("The replay crosses session boundaries within a turn.")


def same_json(expected, imported):
    # Python equality alone conflates JSON booleans, integers and floats.
    if type(expected) is not type(imported):
        return False
    if isinstance(expected, dict):
        return expected.keys() == imported.keys() and all(same_json(expected[key], imported[key]) for key in expected)
    if isinstance(expected, list):
        return len(expected) == len(imported) and all(same_json(a, b) for a, b in zip(expected, imported, strict=True))
    return expected == imported


def verify_export(schema, expected, exported):
    imported = decode(exported)
    check_replay(schema, imported)
    if not same_json(expected, imported):
        raise ValueError("The replay export changed values or types.")
    return imported


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("export", type=Path, help="Path to a new replay export (or an existing export with --check)")
    parser.add_argument("--check", action="store_true", help="Check an independently produced replay export")
    args = parser.parse_args(argv)
    try:
        schema, replay, fixture_hash = load_fixture(args.fixture, args.manifest)
        check_replay(schema, replay)
        if not args.check:
            with args.export.open("xb") as file:
                file.write(encode(replay))
        exported = args.export.read_bytes()
        imported = verify_export(schema, replay, exported)
    except (SchemaError, ValidationError):
        parser.exit(1, "The replay does not match the profile schema.\n")
    except (ValueError, KeyError, OSError, TypeError):
        parser.exit(1, "The replay could not be verified against the supplied contract and export.\n")
    print(json.dumps({"profile": imported["profile"], "profile_version": imported["profile_version"],
                      "fixture_sha256": fixture_hash,
                      "export_sha256": hashlib.sha256(exported).hexdigest(),
                      "events": [event["kind"] for event in imported["events"]],
                      "failure_codes": [event["failure"]["code"] for event in imported["events"]
                                        if event["kind"] == "failed"]}))


if __name__ == "__main__":
    main()
