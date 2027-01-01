"""Supplemental synthetic regression cases. Check location loss, surrounding facts and identifier fragments."""

from __future__ import annotations

import json
import random
import re
import tempfile
from pathlib import Path

import duckdb

from pseudogate.agent_cli import request
from pseudogate.cli import build_gateway, parse_args
from pseudogate.fakes import Fakes

NOTES = (
    "The patient's city of residence is New York.",
    "The patient's state of residence is New York.",
    "The patient resides in New York.",
    "The patient's city of residence is Albany.",
    "The patient's state of residence is Texas.",
    "Caregiver Name: Not Listed\nFollow-up completed.",
    "The patient resides in Cedar Rapids. Callback scheduled.",
    "Emergency Contact Name: Not Provided\nCallback pending.",
    "Caregiver Name: Not Recorded\nPatient Name: Sylvia Brookstone\n"
    "The patient lives in Port Arthur. Retry Completed.",
)
# Different local numbers from the synthetic phone generator's 555-01xx range.
PHONES = ("+1 202 555 8327", "+1 202 555 9468")


def verify(rows):
    if [row[0] for row in rows] != list(range(len(NOTES))):
        raise ValueError("Lost or reordered note")
    for index, parts in ((0, ("New", "York")), (2, ("New", "York")), (3, ("Albany",)), (6, ("Cedar", "Rapids")),
                         (8, ("Port", "Arthur", "Sylvia", "Brookstone"))):
        if any(part.casefold() in rows[index][1].casefold() for part in parts):
            raise ValueError("Residence fragment visible")
    for index, phrase in ((0, "city of residence"), (2, "resides in"), (3, "city of residence"),
                          (5, "Not Listed"), (5, "Follow-up completed"), (6, "Callback scheduled"),
                          (7, "Not Provided"), (7, "Callback pending"), (8, "Not Recorded"),
                          (8, "Patient Name:"), (8, "Retry Completed")):
        if phrase not in rows[index][1]:
            raise ValueError("Contact status or surrounding context lost")
    aliases = {}
    for index, note, details in rows:
        # Check both phone suffixes in both fields, including a fragment moved to another row.
        for cell in (note, details):
            digits = re.sub(r"\D", "", cell)
            if any(re.sub(r"\D", "", raw)[-7:] in digits for raw in PHONES):
                raise ValueError("Source phone suffix visible")
        phone = json.loads(details)["phone"]
        if not phone or aliases.setdefault(index % 2, phone) != phone:
            raise ValueError("Contact identity lost or split")
    if len(set(aliases.values())) != len(PHONES):
        raise ValueError("Contact identities merged")
    return dict(notes=len(rows), state_literals_retained=sum(
        name in rows[index][1] for index, name in ((1, "New York"), (4, "Texas"))
    ))


def measure():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "notes.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE notes(seq INT, body VARCHAR, details VARCHAR)")
            db.executemany("INSERT INTO notes VALUES (?, ?, ?)", [
                (index, text, json.dumps({"phone": PHONES[index % 2]})) for index, text in enumerate(NOTES)
            ])
        config = path.with_suffix(".yaml")
        config.write_text('detect: "off"\npublic: [notes.seq]\nblock_sensitive_output: true\n')
        gateway = build_gateway(parse_args(["--duckdb", str(path), "--config", str(config), "--phi"]))
        try:
            if not gateway.phi_cleaner or not gateway.block_sensitive_output:
                raise ValueError("Required protection unavailable")
            # A random replacement could itself contain one of the source words.
            gateway.phi.fakes = gateway.phi_cleaner.fakes = Fakes(gateway.key, random.Random(20270101))
            result = request(gateway, dict(op="query", sql="SELECT seq, body, details FROM notes ORDER BY seq"))
            if not result["ok"] or result["truncated"] or result["inspection"] != "no-match":
                raise ValueError("Incomplete or flagged notes")
            return verify(result["rows"])
        finally:
            gateway.backend.close()


if __name__ == "__main__":
    print(json.dumps(measure()))
