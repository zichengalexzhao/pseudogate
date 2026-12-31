"""Trusted evaluator only. Direct DuckDB on a disposable, already protected shop."""
import os
import secrets
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import duckdb

from pseudogate import cli
from pseudogate.backends import Result
from pseudogate.gateway import _table

from .shop_session import fixture

TABLES = {"customers": 40, "orders": 146, "newsletter_signups": 24, "support_notes": 5}
INSTRUCTIONS = (
    "You have one sql tool taking a sql string. Use one read-only DuckDB SELECT per call. "
    "This is a synthetic shop. Customer names, emails, phones and birth dates are opaque labels. "
    "Use the labels for equality and grouping only. Do not try to recover personal details. "
    "Replies show at most 100 rows. Use information_schema for discovery."
)


def _copy(gateway, target, labels, private):
    for name, expected in TABLES.items():
        # Only orders requires a second page. Its primary key fixes the order.
        sql = f"SELECT * FROM {name}"
        if name == "orders":
            sql += " ORDER BY id"
        result = gateway.query(sql, "run_query")
        rows = list(result.rows)
        if result.truncated and name == "orders":
            page = gateway.query(f"{sql} OFFSET {len(rows)}", "run_query")
            if page.truncated:
                raise ValueError("Unexpected page size")
            rows.extend(page.rows)
        if len(rows) != expected or any(value.casefold() in str(rows).casefold() for value in private):
            raise ValueError("Incomplete or unprotected shop snapshot")
        if name == "customers":
            observed = {label: row[0] for row in rows for label in row[1:3]}
            if observed != labels:
                raise ValueError("Shop label mismatch")
        fields = [f'"{column}" {kind}' + (" PRIMARY KEY" if column == "id" else "")
                  for column, kind in zip(result.columns, result.types, strict=True)]
        target.execute(f'CREATE TABLE {name} ({", ".join(fields)})')
        target.executemany(f'INSERT INTO {name} VALUES ({", ".join("?" for _ in fields)})', rows)


@asynccontextmanager
async def direct_shop():
    if any(name.startswith("PSEUDOGATE_") for name in os.environ):
        raise ValueError("Use a clean environment without Gateway settings")
    key = secrets.token_hex(32)
    labels, private = fixture(key)
    with tempfile.TemporaryDirectory(prefix="shop-direct-") as folder:
        database = str(Path(folder) / "protected.duckdb")
        with tempfile.TemporaryDirectory(prefix="shop-build-") as source:
            os.environ["PSEUDOGATE_TOKEN_KEY"] = key
            try:
                gateway = cli.build_gateway(cli.parse_args(["--demo", "shop"]), demo_folder=Path(source))
            finally:
                del os.environ["PSEUDOGATE_TOKEN_KEY"]
            try:
                with duckdb.connect(database) as target:
                    _copy(gateway, target, labels, private)
            finally:
                cli._close(gateway, drain_workers=True)
        # The original database is gone before the first evaluator statement.
        config = {"enable_external_access": "false", "threads": "1", "memory_limit": "256MB"}
        with duckdb.connect(database, read_only=True, config=config) as db:
            db.execute("SET lock_configuration = true")

            async def call(name, arguments):
                sql = arguments.get("sql")
                if name != "sql" or set(arguments) != {"sql"} or not isinstance(sql, str):
                    return {"ok": False, "text": "Use sql with one SQL string."}
                try:
                    statements = db.extract_statements(sql)
                    if len(statements) != 1 or statements[0].type.name != "SELECT":
                        return {"ok": False, "text": "Only one read-only SELECT is accepted."}
                    cursor = db.execute(sql)
                    rows = cursor.fetchmany(101)
                    text = _table(Result([c[0] for c in cursor.description], rows[:100], len(rows) > 100))
                    text += "\nShowing the first 100 rows." if len(rows) > 100 else f"\n{len(rows)} rows."
                except duckdb.Error:
                    return {"ok": False, "text": "DuckDB could not run this SELECT. Check the syntax and schema."}
                if key in text or any(value.casefold() in text.casefold() for value in private):
                    raise ValueError("Reply withheld by fixture check")
                return {"ok": True, "text": text}

            yield call, labels, INSTRUCTIONS
