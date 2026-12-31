"""Private synthetic terminal trials. No operator database or credentials are accepted."""

import argparse
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from pseudogate.agent_cli import request
from pseudogate.cli import _close, apply_source, build_gateway, parse_args

SCENARIOS = {
    "clinic": (
        "Which doctor earned the most in settled claims? Give the doctor code and total cents.",
        """
        CREATE TABLE doctors(id INTEGER PRIMARY KEY, code TEXT UNIQUE);
        CREATE TABLE claims(id INTEGER PRIMARY KEY, provider INTEGER REFERENCES doctors(id),
                            state TEXT, paid_cents INTEGER);
        CREATE TABLE revenue(period TEXT, budget INTEGER);
        INSERT INTO doctors VALUES(1,'D1'),(2,'D2'),(3,'D3');
        INSERT INTO claims VALUES(1,2,'settled',2700),(2,1,'settled',4100),(3,2,'settled',1900),
                                 (4,1,'pending',8200),(5,3,'reversed',9600);
        INSERT INTO revenue VALUES('May',70000);
        """,
    ),
    "energy": (
        "Which grid zone recorded the most kWh in May 2025? Give the zone and total.",
        """
        CREATE TABLE meters(meter_code TEXT PRIMARY KEY, zone TEXT);
        CREATE TABLE readings(meter_code TEXT, observed_on DATE, kwh INTEGER);
        CREATE TABLE maintenance(ticket TEXT, zone TEXT, planned_kwh INTEGER);
        INSERT INTO meters VALUES('m3','west'),('m2','east'),('m1','west');
        INSERT INTO readings VALUES('m3','2025-05-31',40),('m2','2025-05-02',59),
            ('m1','2025-05-01',30),('m2','2025-06-01',310),('m2','2025-04-30',120);
        """,
    ),
    "education": (
        "List each course code with the number of distinct students who completed it, including courses with zero.",
        """
        CREATE TABLE courses(code TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE enrollments(course TEXT REFERENCES courses(code), student_id INTEGER, outcome TEXT);
        CREATE TABLE activities(id INTEGER PRIMARY KEY, points INTEGER);
        INSERT INTO courses VALUES('A','Data'),('B','Art'),('C','Math');
        INSERT INTO enrollments VALUES('A',1,'completed'),('A',1,'completed'),('B',2,'completed'),
                                      ('B',3,'completed'),('C',2,'pending');
        """,
    ),
}


def fixture(path, scenario):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCENARIOS[scenario][1])


def run(scenario, arm, directory):
    if any(k.startswith("PSEUDOGATE_") for k in os.environ):
        raise ValueError("Use a clean synthetic environment")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as folder, (directory / f"{scenario}-{arm}.jsonl").open("x") as journal:
        def record(**data):
            print(json.dumps(dict(ms=round((time.monotonic()-start)*1000), **data)), file=journal, flush=True)

        path = Path(folder) / "study.sqlite"
        fixture(path, scenario)
        config = Path(folder) / "labels.yaml"
        config.write_text("detect: names\n", encoding="utf-8")
        print(SCENARIOS[scenario][0], flush=True)
        if arm == "choice":
            options = ["direct", "gateway"] if scenario != "energy" else ["gateway", "direct"]
            descriptions = {"direct": "SQLite shell with schema inspection",
                            "gateway": "pseudogate JSON session with startup catalog"}
            print("Choose one by sending its name on a line.", [(k, descriptions[k]) for k in options], flush=True)
            arm = input().strip()
        if arm not in ("gateway", "direct"):
            raise ValueError("Expected direct or gateway")
        record(arm=arm, scenario=scenario)
        g = None
        try:
            if arm == "gateway":
                args = parse_args(["--sqlite", str(path), "--config", str(config)])
                apply_source(args, {})
                g = build_gateway(args, value_hints=False)
                print(json.dumps(request(g, {"op": "catalog"})), flush=True)
            else:
                db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            print('Send {"sql":"SELECT ..."} or {"schema":true}. Finish with {"answer":...}. Up to 8 calls.', flush=True)
            for turn in range(9):
                item = json.loads(input())
                if set(item) == {"answer"}:
                    record(answer=item["answer"])
                    print("complete", flush=True)
                    return
                if turn == 8:
                    raise ValueError("Call limit")
                if item == {"schema": True}:
                    reply = request(g, {"op": "catalog"}) if g else db.execute(
                        "SELECT sql FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
                elif g:
                    reply = request(g, {"op": "query", "sql": item["sql"]})
                else:
                    sql = item["sql"].strip()
                    if sql.lower().split()[0] not in {"select", "with"}:
                        raise ValueError("Read-only SELECT required")
                    try:
                        cursor = db.execute(sql)
                        reply = {"columns": [c[0] for c in cursor.description], "rows": cursor.fetchmany(100)}
                    except sqlite3.Error:
                        reply = {"error": "SQLite rejected the query."}
                record(request=item, reply=reply)
                print(json.dumps(reply), flush=True)
        finally:
            if g:
                _close(g, drain_workers=True)
            elif arm == "direct":
                db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("arm", choices=("direct", "gateway", "choice"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    run(args.scenario, args.arm, args.directory)
