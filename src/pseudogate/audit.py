"""The audit log: one JSON line for each query an agent or a Postgres client sends, for
each lookup ``pseudogate reveal`` makes, and for each run of ``pseudogate token``.

A line says who asked (the MCP client and, over HTTP, the person signed in), what they
sent, what pseudogate sent to the database, which tables and columns that reads, and how
many rows came back. It never holds a value the database returned, nor the text of a
database error, which can quote a cell. In PHI mode the SQL sent to the database is logged
with the stand-ins the agent typed, not the keyed tokens they were swapped for, so the log
never links a stand-in to its token.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .backends import Result
from .rewrite import Rewritten
from .tokens import TOKEN_HEX_DIGITS, TOKEN_IN_TEXT
from .valuescan import FREE_TEXT


@dataclass
class Entry:
    """One query, filled in as the gateway handles it."""

    tool: str
    sql: str | None  # None for a reveal lookup or a token run, which take a token or values, not SQL
    client: str | None = None
    user: dict | None = None  # who signed in over HTTP: subject, name and client_id; None over stdio
    # A small-domain refusal follows the combined result statement; a keyword search may stop after its first read.
    outcome: str = "error"
    estimate_only: bool = False
    estimated_bytes: int | None = None
    reason: str | None = None  # why pseudogate refused it, or timeout for an error at query_timeout
    query: Rewritten | None = None  # set once the query is sent to the database
    result: Result | None = None  # the rows the agent receives
    phi: bool = False  # PHI mode was on
    stored_text: bool = False  # the reply holds text cells the gateway marks as stored data
    built_marks: bool = False  # the reply shows [personal data] in a column whose value the query builds
    # The token kinds to log in place of those read from the result's rows: in PHI mode, read
    # before stand-ins replace them, and for a token run, the kind the person asked for.
    kinds: set[str] | None = None
    token: str | None = None  # the token a reveal lookup looks for; never the value it finds
    # The query that read each searched column whole before a keyword search on cleaned text.
    search_sql: list[str] = field(default_factory=list)
    # The trusted editor needs actual backend dispatches, not a rewrite that may still be refused.
    # Keep this off the legacy audit projection. The flag means the backend returned a result.
    executions: list[tuple[Rewritten, bool]] | None = None
    at: datetime.datetime = field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc))
    started: float = field(default_factory=time.monotonic)

    inspection: str | None = None

    def fields(self) -> dict:
        query, result = self.query, self.result
        fields = {
            "time": self.at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "client": self.client,
            "user": self.user,
            "tool": self.tool,
            "outcome": self.outcome,
            "reason": self.reason,
            "sql": self.sql,
            "rewritten_sql": (query.log_sql or query.sql) if query else None,
            "tables": [table.display_name for table in query.tables] if query else [],
            "columns": [
                {
                    "table": table.display_name,
                    "column": column.name,
                    "kind": column.kind or (FREE_TEXT if column.clean_text else None),
                    "how": column.labelled or column.detected or None,
                }
                for table, column in query.columns
            ]
            if query
            else [],
            "token_kinds": sorted(self.kinds if self.kinds is not None else token_kinds(result.rows)) if result else [],
            "rows": len(result.rows) if result else None,
            "truncated": result.truncated if result else None,
            "ms": round((time.monotonic() - self.started) * 1000),
        }
        if query is not None and query.parts:
            fields["parts"] = [
                {"table": table.display_name, "column": column.part_name, "part_of": column.name, "part": column.part}
                for table, column in query.parts
            ]
        if query is not None and query.group_counts:
            # How many groups were left out for holding too few people; never what they held.
            fields["hidden_groups"] = result.hidden_groups if result else None
        if self.estimate_only:
            fields.update(estimate_only=True, estimated_bytes=self.estimated_bytes)
        if self.phi:
            fields["phi"] = "safe_harbor"
        if self.token is not None:
            fields["token"] = self.token
        if self.search_sql:
            fields["search_sql"] = self.search_sql
        if self.inspection and self.inspection != "no-match":
            fields["inspection"] = self.inspection
        return fields


def token_kinds(rows: list[tuple]) -> set[str]:
    """The kinds of the tokens in result rows, such as EMAIL; the rows themselves are not kept."""
    kinds: set[str] = set()
    pending = [value for row in rows for value in row]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            kinds.update(match.group(0)[: -TOKEN_HEX_DIGITS - 1] for match in TOKEN_IN_TEXT.finditer(value))
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
    return kinds


class AuditLog:
    """Appends lines to a file, one write and flush per query, safe across threads."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        # A new file is readable by its owner only: the SQL an agent sends can quote a value it was told.
        descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self._file = os.fdopen(descriptor, "a", encoding="utf-8")
        self._lock = threading.Lock()

    def write(self, entry: Entry) -> None:
        line = json.dumps(entry.fields(), ensure_ascii=False)
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()

    def close(self) -> None:
        with self._lock:
            self._file.close()
