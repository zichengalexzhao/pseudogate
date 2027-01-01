"""Synthetic retry sequence independent of the trace generator. Test the default policy."""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

import duckdb

from pseudogate.agent_cli import run

PEOPLE = ("Sylvia Brookstone", "Arthur Fielding")
PHONE = ("+1 202 555 8327", "+1 202 555 9468")
SECRET = "synthetic-queue-private-credential"
EVENTS = (
    (0, "check_queue", 429, "Rate limit exceeded"),
    (1, "fetch_status", 504, "Gateway timeout"),
    (0, "check_queue", 200, None),
    (1, "fetch_status", 200, None),
)


def fixture():
    events = []
    for person, tool, code, error in EVENTS:
        args = dict(patient_name=PEOPLE[person], phone=PHONE[person], api_key=SECRET,
                    address=dict(street="3718 Cobalt Lane", city="Denver", zip="80216"),
                    image_url=dict(url="https://example.org/records/B4vu9"), session_start="2024-07-23T11:42:56Z")
        events.append(dict(type="tool_call", name=tool, status_code=code, error=error,
                           status="error" if error else "success", arguments=json.dumps(args)))
    return json.dumps(events)


def inspect_wire(text, *, restricted=False):
    forbidden = ("Sylvia", "Brookstone", "Arthur", "Fielding", "private-credential", "Cobalt",
                 "Denver", "example.org", "B4vu9", "07-23", "11:42")
    if any(word.casefold() in text.casefold() for word in forbidden):
        raise ValueError("Sensitive argument, node or label fragment returned")
    catalog, result = map(json.loads, text.splitlines())
    if not catalog["ok"] or not result["ok"] or result["truncated"] or len(result["rows"]) != 1:
        raise ValueError("Incomplete queue trace")
    payload, node, mixed = result["rows"][0]
    calls = json.loads(payload)
    patients, aliases = {}, {}
    if len(calls) != len(EVENTS) or "sylvia.brookstone" in node.casefold():
        raise ValueError("Event count changed or raw node returned")
    for event, (person, tool, code, diagnostic) in zip(calls, EVENTS, strict=True):
        args = json.loads(event["arguments"])
        if args["address"] != dict.fromkeys(("street", "city", "zip")) or set(args["image_url"]) != {"url"}:
            raise ValueError("Protected argument structure changed")
        if any(suffix in str(args["phone"]) for suffix in ("8327", "9468")):
            raise ValueError("Planted phone suffix returned")
        if "session_start" not in args or not args["patient_name"]:
            raise ValueError("Argument missing")
        if patients.setdefault(person, args["patient_name"]) != args["patient_name"]:
            raise ValueError("Patient split")
        if aliases.setdefault(tool, event["name"]) != event["name"] or (event["name"] == tool) == restricted:
            raise ValueError("Tool mapping or owner scope changed")
        if (event["type"], event["status"], event["status_code"], event["error"]) != (
                "tool_call", "error" if diagnostic else "success", code, diagnostic):
            raise ValueError("Lost event order or error association")
    if len(set(patients.values())) != 2 or len(set(aliases.values())) != 2:
        raise ValueError("Merged identities")
    labels = [call["name"] for call in json.loads(mixed)]
    if len(labels) != 3 or not all(labels) or labels[0] != labels[2] or labels[0] == labels[1]:
        raise ValueError("Mixed-label continuity changed")


def measure(*, restricted=False):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "queue.duckdb"
        sensitive = ("fetch_Sylvia_Brookstone", "check_" + SECRET, "fetch_Sylvia_Brookstone")
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE app(events VARCHAR, task_path VARCHAR, mixed VARCHAR)")
            db.execute("INSERT INTO app VALUES (?,?,?)", [
                fixture(), "~__pregel_pull, sylvia.brookstone@example.org",
                json.dumps([dict(type="tool_call", name=label) for label in sensitive]),
            ])
        config = path.with_suffix(".yaml")
        config.write_text('phi: safe_harbor\ndetect: "off"\n' + ("phi_tool_names: []\n" if restricted else ""))
        requests = io.StringIO(json.dumps({"op": "query", "sql": "SELECT events, task_path, mixed FROM app"}) + "\n")
        output = io.StringIO()
        if run(["session", "--duckdb", str(path), "--config", str(config)], requests, output):
            raise ValueError("PHI session failed")
        inspect_wire(output.getvalue(), restricted=restricted)


if __name__ == "__main__":
    measure()
    measure(restricted=True)
    print("Default and restricted queue traces retained expected protection and event associations.")
