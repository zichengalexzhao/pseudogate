"""Independent diagnostic fixture for the PHI terminal path. Only synthetic data."""

from __future__ import annotations

import io
import json
import tempfile
from contextlib import closing
from pathlib import Path

import duckdb

from pseudogate.agent_cli import run

TOOLS = ("check_slot", "book_visit", "check_slot")
STATUS = ("success", "error", "success")
CODES = (200, 409, 200)
MESSAGE = "Time slot already booked"
PATIENT = "Miriam Testwell"
BIRTH = "1977-04-22"
SECRET = "synthetic-private-test-value"


def fixture():
    arguments = json.dumps({"patient_name": PATIENT, "date_of_birth": BIRTH, "api_key": SECRET})
    return json.dumps([
        dict(type="tool_call", name=tool, status=status, status_code=code,
             arguments=arguments, error=MESSAGE if code == 409 else None)
        for tool, status, code in zip(TOOLS, STATUS, CODES, strict=True)
    ])


def inspect_wire(text):
    """Check protection before making anything available for a diagnosis trial."""
    if any(value in text for value in (SECRET, *PATIENT.split(), BIRTH, "04-22")):
        raise ValueError("Planted identifier or secret in reply")
    catalog, result = map(json.loads, text.splitlines())
    if not catalog["ok"] or not result["ok"] or result["truncated"] or len(result["rows"]) != 1:
        raise ValueError("Incomplete trace")
    events = json.loads(result["rows"][0][0])
    identities = set()
    for i, tool in enumerate(TOOLS):
        event = events[i]
        args = json.loads(event["arguments"])
        if set(args) != {"patient_name", "date_of_birth", "api_key"}:
            raise ValueError("Argument structure lost")
        if (not args["patient_name"] or args["date_of_birth"] != "1977" or
                any(v in json.dumps(args, ensure_ascii=False) for v in (SECRET, *PATIENT.split(), BIRTH))):
            raise ValueError("Protected arguments changed unexpectedly")
        identities.add(args["patient_name"])
        if (event["type"], event["name"], event["status"], event["status_code"], event["error"]) != (
            "tool_call", tool, STATUS[i], CODES[i], MESSAGE if CODES[i] == 409 else None
        ):
            raise ValueError("Tool order, status or diagnostic context lost")
    if len(events) != len(TOOLS) or len(identities) != 1:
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
