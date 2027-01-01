"""Independent diagnostic fixture for the PHI terminal path. Only synthetic data."""

from __future__ import annotations

import io
import json
import tempfile
from contextlib import closing
from pathlib import Path

import duckdb

from pseudogate.agent_cli import run

TOOLS = ("check_slot", "book_visit", "check_slot", "check_slot", "check_slot")
STATUS = ("success", "error", "error", "success", "success")
CODES = (200, 409, 503, 200, 200)
MESSAGES = {409: "Time slot already booked", 503: "Service unavailable"}
PATIENT = "Miriam Testwell"
SECOND = "Lucas Meadowcroft"
PATIENTS = (PATIENT, PATIENT, SECOND, PATIENT, SECOND)
BIRTH = "1977-04-22"
SECRET = "synthetic-private-test-value"


def fixture():
    return json.dumps([
        dict(type="tool_call", name=tool, status=status, status_code=code,
             arguments=json.dumps({"patient_name": patient, "date_of_birth": BIRTH, "api_key": SECRET}),
             error=MESSAGES.get(code))
        for tool, status, code, patient in zip(TOOLS, STATUS, CODES, PATIENTS, strict=True)
    ])


def inspect_wire(text):
    """Check protection before making anything available for a diagnosis trial."""
    if any(value in text for value in (SECRET, *PATIENT.split(), *SECOND.split(), BIRTH, "04-22")):
        raise ValueError("Planted identifier or secret in reply")
    catalog, result = map(json.loads, text.splitlines())
    if not catalog["ok"] or not result["ok"] or result["truncated"] or len(result["rows"]) != 1:
        raise ValueError("Incomplete trace")
    events = json.loads(result["rows"][0][0])
    if len(events) != len(TOOLS):
        raise ValueError("Trace length changed")
    identities = {}
    for i, tool in enumerate(TOOLS):
        event = events[i]
        args = json.loads(event["arguments"])
        if set(args) != {"patient_name", "date_of_birth", "api_key"}:
            raise ValueError("Argument structure lost")
        if (not args["patient_name"] or args["date_of_birth"] != "1977" or
                any(v in json.dumps(args, ensure_ascii=False) for v in (SECRET, *PATIENT.split(), *SECOND.split(), BIRTH))):
            raise ValueError("Protected arguments changed unexpectedly")
        if identities.setdefault(PATIENTS[i], args["patient_name"]) != args["patient_name"]:
            raise ValueError("One patient split across multiple stand-ins")
        if (event["type"], event["name"], event["status"], event["status_code"], event["error"]) != (
            "tool_call", tool, STATUS[i], CODES[i], MESSAGES.get(CODES[i])
        ):
            raise ValueError("Tool order, status or diagnostic context lost")
    if len(set(identities.values())) != len(set(PATIENTS)):
        raise ValueError("Trace continuity lost")
    return events


def measure():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "clinic.duckdb"
        with closing(duckdb.connect(str(path))) as db:
            db.execute("CREATE TABLE visits(events VARCHAR)")
            db.execute("INSERT INTO visits VALUES (?)", [fixture()])
        config = path.with_suffix(".yaml")
        config.write_text('phi: safe_harbor\ndetect: "off"\nphi_tool_names: [check_slot, book_visit]\n')
        request = io.StringIO(json.dumps({"op": "query", "sql": "SELECT events FROM visits"}) + "\n")
        output = io.StringIO()
        if run(["session", "--duckdb", str(path), "--config", str(config)], request, output):
            raise ValueError("Unable to start PHI session")
        return inspect_wire(output.getvalue())


if __name__ == "__main__":
    measure()
    print("Protected trace retained tool order, failure detail and identity continuity.")
