"""The report `pseudogate check` prints: one line per fact, as text or JSON.

Each line has a status: ok, warn (the server serves, but something is worth fixing) or
problem (the server would serve nothing, or the database can be reached without it). A
line names tables, columns, kinds, paths and variable names, never a value from the
database, a password or the token key.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

STATUSES = ("ok", "warn", "problem")
MAX_LISTED_TABLES = 30  # in the text form; --json lists every table

HOW = {
    "config": "labelled in the config file",
    "dbt": "labelled in dbt meta",
    "policy_tag": "labelled by a BigQuery policy tag",
    "name": "detected by its name",
    "values": "detected by its values",
    "strict": "tokenized by strict mode",
}


@dataclass
class Line:
    status: str
    item: str  # source, database, tables, detected, token, hidden, raw, text, phi, key, secrets, logging, extras, audit, credentials or config
    text: str
    data: dict = field(default_factory=dict)
    fix: str | None = None
    browser_text: str | None = None


@dataclass
class Report:
    lines: list[Line] = field(default_factory=list)
    # The browser needs presence even when check's text and JSON have no line for a missing item.
    saved_secrets: dict[str, bool | None] = field(default_factory=dict)
    password_in_settings: bool | None = None
    closed_tables: frozenset[str] = frozenset()
    column_counts: Counter[str] = field(default_factory=Counter)

    def add(self, status: str, item: str, text: str, *, fix: str | None = None,
            browser_text: str | None = None, **data) -> None:
        assert status in STATUSES
        self.lines.append(Line(status, item, text, data, fix, browser_text))

    @property
    def problems(self) -> int:
        return sum(line.status == "problem" for line in self.lines)

    @property
    def ready(self) -> bool:
        return not self.problems

    def text(self) -> str:
        out = [f"{line.status:<8}{line.item}: {line.text}" for line in self.lines]
        if self.ready:
            out.append("ready: an MCP client can start pseudogate with these settings")
        else:
            out.append(f"not ready: {self.problems} problem{'s' if self.problems != 1 else ''} above")
        return "\n".join(out)

    def json(self) -> str:
        return json.dumps(
            {
                "ready": self.ready,
                "problems": self.problems,
                "lines": [{"status": l.status, "item": l.item, "text": l.text, **l.data} for l in self.lines],
            },
            indent=2,
        )


def tables_text(names: list[str], schemas: list[str]) -> str:
    shown = names[:MAX_LISTED_TABLES]
    more = f", and {len(names) - len(shown)} more (see --json)" if len(names) > len(shown) else ""
    where = ", ".join(schemas) if schemas else "the default schema"
    return f"{len(names)} served from {where}: {', '.join(shown)}{more}"
