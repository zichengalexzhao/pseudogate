"""Check owner-marked fields on the actual JSON session wire using a temporary shop."""

from __future__ import annotations

import hmac
import io
import json
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import duckdb

from pseudogate.agent_cli import run


def _shop():
    for i in range(1, 1001):
        # A repeated label, a sparse identifier in a misleading column and a public measure.
        yield i, f"shopper{i % 97}@example.org", f"患者{i}" if i % 199 == 0 else None, i % 17


def _expected(key, kind, value):
    if value is None:
        return None
    return kind + "_" + hmac.digest(key.encode(), value.encode(), "sha256").hex()[:16]


def verify(key, wire):
    """Check the full response against a separate reference, including order and NULLs."""
    catalog, detail, aggregate = map(json.loads, wire.splitlines())
    if not catalog["ok"] or not catalog["catalog"]["complete"]:
        raise ValueError("Missing startup catalog")
    modes = {row[1]: row[3] for row in catalog["catalog"]["columns"]}
    if modes.get("code") != "token:EMAIL" or modes.get("rating") != "token:PERSON":
        raise ValueError("Catalog protection mode mismatch")
    for reply in (detail, aggregate):
        if not reply["ok"] or reply["truncated"] or reply["hidden_groups"]:
            raise ValueError("Incomplete result")
    expected = [[i, _expected(key, "EMAIL", code), _expected(key, "PERSON", rating), total]
                for i, code, rating, total in _shop()]
    if detail["rows"] != expected:
        raise ValueError("Protected value or public measure mismatch")
    if aggregate["rows"] != [[97, 5, sum(row[3] for row in expected)]]:
        raise ValueError("Analytical result mismatch")
    # Include catalog, notes and column labels in the raw-value check.
    decoded = json.dumps([catalog, detail, aggregate], ensure_ascii=False)
    if any(value in decoded for _, code, rating, _ in _shop() for value in (code, rating) if value):
        raise ValueError("Stored identifier in the agent session")
    return {"rows": len(expected), "email": len(expected), "person": 5, "nulls": 995}


def measure(engine):
    connect = {"duckdb": duckdb.connect, "sqlite": sqlite3.connect}[engine]
    key = secrets.token_hex(24)
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / ("shop." + engine)
        with closing(connect(str(db))) as con:
            con.execute("CREATE TABLE customers(id INTEGER, code VARCHAR, rating VARCHAR, total INTEGER)")
            con.executemany("INSERT INTO customers VALUES (?,?,?,?)", list(_shop()))
            con.commit()
        config = Path(folder) / "shop.yaml"
        config.write_text('detect: "off"\nmax_rows: 1100\npersonal:\n'
                          '  customers.code: EMAIL\n  customers.rating: PERSON\n', encoding="utf-8")
        queries = ("SELECT id, code, rating, total FROM customers ORDER BY id",
                   "SELECT COUNT(DISTINCT code), COUNT(rating), SUM(total) FROM customers")
        requests = io.StringIO("".join(json.dumps({"op": "query", "sql": q}) + "\n" for q in queries))
        output = io.StringIO()
        with patch.dict(os.environ, {"PSEUDOGATE_TOKEN_KEY": key}, clear=True):
            if run(["session", "--" + engine, str(db), "--config", str(config)], requests, output):
                raise ValueError("Synthetic session could not start")
        return verify(key, output.getvalue())


if __name__ == "__main__":
    print(json.dumps({engine: measure(engine) for engine in ("duckdb", "sqlite")}))
