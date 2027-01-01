"""Synthetic log regression through standard and PHI terminal sessions."""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch

import duckdb

from pseudogate.agent_cli import run


def verify(rows, result, *, nested_control):
    allowed = {"no-match", "possible-match"} if nested_control else {"no-match"}
    if not result["ok"] or result["truncated"] or result["hidden_groups"] or result["inspection"] not in allowed:
        raise ValueError("Incomplete or flagged log projection")
    emails = {text.split("owner=")[1].split("@")[0] for _, text in rows}
    suffixes = {re.sub(r"\D", "", text.split("mobile=")[1])[-7:] for _, text in rows}
    aliases = ({}, {})
    for (seq, source), (order, text, nested, *other) in zip(rows, result["rows"], strict=True):
        match = re.fullmatch(r"Queue retry \| owner=([^;\n]+); mobile=(.+)", text)
        if seq != order or not match:
            raise ValueError("Operation, order or assignment lost")
        email, phone = source.partition("owner=")[2].split("; mobile=")
        for known, original, alias in zip(aliases, (email, phone), match.groups(), strict=True):
            if known.setdefault(original, alias) != alias:
                raise ValueError("Repeated contact changed")
        for cell in (text, nested, *other):
            if any(local in cell.casefold() for local in emails):
                raise ValueError("Source mail fragment in log")
            if any(digits in re.sub(r"[ ().+-]", "", cell) for digits in suffixes):
                raise ValueError("Source phone fragment in log")
        if nested_control and json.loads(nested)["api_key"] != other[0]:
            raise ValueError("Nested secret and owner-labeled copies did not get the same token")
        if any(label in cell for cell in (nested, *other) for label in ("Queue retry", "owner=", "mobile=")):
            raise ValueError("Whole-field masking lost")
    for known in aliases:
        if len(set(known.values())) != len(known):
            raise ValueError("Distinct contact identities merged")


def measure(phi, *, nested_control=False):
    rows = [(i, f"Queue retry | owner=case{71148+i}@example.org; mobile=+1 202 555 {8526+i}") for i in range(25)]
    rows.append((len(rows), rows[0][1]))
    rows.append((len(rows), rows[0][1].replace("8526", "8527")))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "log.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE notices(seq INT, body VARCHAR, nested VARCHAR, private_field VARCHAR)")
            db.executemany("INSERT INTO notices VALUES (?,?,?,?)", [
                (i, text, json.dumps({"api_key": text}), text) for i, text in rows
            ])
        config = path.with_suffix(".yaml")
        mode = "phi: safe_harbor\npublic: [notices.seq]" if phi else "clean_free_text: true\npersonal:\n  notices.private_field: SECRET"
        # A standard token under api_key can itself trigger a credential warning.
        # Observe that separate nested projection without exempting token-shaped text.
        block = not nested_control
        config.write_text(f'detect: "off"\nblock_sensitive_output: {str(block).lower()}\n{mode}\n')
        extra = "nested" if phi else "nested, private_field" if nested_control else "private_field"
        sql = f"SELECT seq, body, {extra} FROM notices ORDER BY seq"
        stdin = io.StringIO(json.dumps(dict(op="query", sql=sql)) + "\n")
        stdout = io.StringIO()
        with patch.dict(os.environ, {"PSEUDOGATE_TOKEN_KEY": secrets.token_hex(32)}):
            if run(["session", "--duckdb", str(path), "--config", str(config)], stdin, stdout):
                raise ValueError("Log session failed")
        catalog, result = map(json.loads, stdout.getvalue().splitlines())
        policy = catalog["catalog"]["protection"]
        if (policy["mode"], policy["text"], policy["independent_output_inspection"]) != (
            "phi" if phi else "standard", "active", "block" if block else "monitor"
        ):
            raise ValueError("Wrong log protection settings")
        verify(rows, result, nested_control=nested_control)
        return dict(rows=len(rows), inspection=result["inspection"])


if __name__ == "__main__":
    print(json.dumps({"standard": measure(False), "phi": measure(True), "standard_nested": measure(False, nested_control=True)}))
