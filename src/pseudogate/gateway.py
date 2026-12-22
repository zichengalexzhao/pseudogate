"""The three agent tools, as plain methods that return short text."""

from __future__ import annotations

import datetime
import decimal
import logging
import time

from .audit import AuditLog, Entry
from .backends import DatabaseError, Result, human_bytes
from .catalog import Catalog
from .rewrite import DIALECT_NAMES, Refused, rewrite
from .tokens import TokenKey

logger = logging.getLogger("pseudogate")

MAX_CELL_CHARS = 200
SAMPLE_ROWS = 3


class GatewayError(Exception):
    """A refusal or database error, worded for the agent.

    ``reason`` names the check that refused the query before the database saw it, such as
    ``read-only``; it is None when the database rejected it or a result was withheld.
    """

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


class Gateway:
    def __init__(
        self,
        backend,
        catalog: Catalog,
        key: TokenKey,
        *,
        max_rows: int = 100,
        allow_functions: frozenset[str] = frozenset(),
        cleaner=None,
        column_cleaner=None,
        scan=None,
        audit: AuditLog | None = None,
    ):
        self.backend = backend
        self.catalog = catalog
        self.key = key
        self.max_rows = max_rows
        self.allow_functions = frozenset(name.lower() for name in allow_functions)
        self.cleaner = cleaner  # cleans every result
        self.column_cleaner = column_cleaner  # cleans results that read a column found to hold personal text
        self.scan = scan
        self.audit = audit

    def list_tables(self) -> str:
        lines = [
            f"Tables you can read ({DIALECT_NAMES[self.catalog.dialect]}). "
            "Columns marked as tokens come back as stable tokens such as EMAIL_0123456789abcdef: "
            "the same value always gives the same token, so you can join, group and count on them."
        ]
        waiting = self.scan.waiting() if self.scan else frozenset()
        for table in self.catalog.tables:
            line = f"- {table.display_name} ({len(table.columns)} columns)"
            if table.personal:
                line += "; tokens: " + ", ".join(_listed(column) for column in table.columns if column.kind)
            cleaned = [c.name for c in table.columns if c.clean_text]
            if cleaned:
                line += "; personal data inside text is replaced by tokens in: " + ", ".join(
                    f"{name} (detected by values)" for name in cleaned
                )
            if waiting and table.display_name in waiting:
                line += "; " + self.scan.refusal(table).rstrip(".").replace("Still checking", "still checking")
            if table.description:
                line += f". {table.description}"
            lines.append(line)
        logger.info("list_tables ok tables=%d", len(self.catalog.tables))
        return self._checked("\n".join(lines))

    def describe_table(self, table: str, client: str | None = None, user: dict | None = None) -> str:
        found = self.catalog.find(table)
        if found is None:
            logger.info("describe_table refused reason=unknown-table")
            raise GatewayError(f"Table {table} is not available. Call list_tables to see the tables you can read.")
        lines = [f"{found.display_name}" + (f": {found.description}" if found.description else "")]
        lines.append("| column | type | comes back as | description |")
        lines.append("| --- | --- | --- | --- |")
        for column in found.columns:
            shown = f"token {column.kind}_..." if column.kind else "text, personal data replaced" if column.clean_text else "value"
            lines.append(f"| {column.name} | {column.type} | {shown} | {_cell(column.description)} |")
        ref = self.catalog.table_ref(found).sql(dialect=self.catalog.dialect)
        result = self._run(f"SELECT * FROM {ref} LIMIT {SAMPLE_ROWS}", "describe_table", client, user)
        lines += ["", "Sample rows (personal columns already tokenized):", _table(result)]
        return self._checked("\n".join(lines))

    def run_query(self, sql: str, client: str | None = None, user: dict | None = None) -> str:
        """``client`` is the name the MCP client gave and ``user`` who signed in over HTTP, for the audit log."""
        result = self._run(sql, "run_query", client, user)
        lines = [_table(result)]
        if result.truncated:
            lines.append(
                f"Showing the first {self.max_rows} rows; more rows were cut. "
                "Add filters, GROUP BY or a smaller LIMIT to see fewer."
            )
        else:
            lines.append(f"{len(result.rows)} row{'s' if len(result.rows) != 1 else ''}.")
        if result.bytes_scanned is not None:
            lines.append(f"Scanned {human_bytes(result.bytes_scanned)}.")
        return self._checked("\n".join(lines))

    def _run(self, sql: str, tool: str, client: str | None = None, user: dict | None = None) -> Result:
        entry = Entry(tool, sql, client, user)
        try:
            result = self._query(entry)
        except Exception:
            self._audit(entry)
            raise
        self._audit(entry)
        return result

    def _audit(self, entry: Entry) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(entry)
        except (OSError, ValueError) as error:
            # No result leaves without its line: an audit log that skips queries cannot be trusted.
            logger.error("could not write the audit log error=%s", type(error).__name__)
            raise GatewayError(
                "The result was withheld because pseudogate could not write its audit log. "
                "Ask the person running pseudogate to check it."
            ) from None

    def _query(self, entry: Entry) -> Result:
        sql, tool = entry.sql, entry.tool
        cleaner = self.cleaner
        try:
            # Read before rewriting: a table that finishes its check during the rewrite
            # was rewritten without its detected columns and must still wait.
            waiting = self.scan.waiting() if self.scan else frozenset()
            query = rewrite(sql, self.catalog, max_rows=self.max_rows, allow_functions=self.allow_functions)
            for table in query.tables:
                if table.display_name in waiting:
                    raise Refused("still-checking", self.scan.refusal(table))
            only = None  # clean every output column
            if cleaner is None and self.column_cleaner and query.text_columns != frozenset():
                cleaner, only = self.column_cleaner, query.text_columns
            entry.query = query
            result = self.backend.execute(query, self.key, self.max_rows)
            if cleaner:
                entry.outcome = "withheld"  # until cleaning succeeds
                result = self._clean(result, cleaner, only)
        except Refused as refusal:
            entry.outcome, entry.reason = "refused", refusal.reason
            logger.info("%s refused reason=%s", tool, refusal.reason)
            raise GatewayError(self._checked(refusal.message), refusal.reason) from None
        except DatabaseError as error:
            logger.info("%s database-error", tool)
            raise GatewayError(self._checked(f"The database rejected the query: {self._clean_error(str(error), cleaner)}")) from None
        logger.info(
            "%s ok rows=%d cut=%s tables=%s ms=%d",
            tool,
            len(result.rows),
            "yes" if result.truncated else "no",
            ",".join(t.display_name for t in query.tables),
            (time.monotonic() - entry.started) * 1000,
        )
        entry.outcome, entry.result = "ok", result
        return result

    def _clean_error(self, message: str, cleaner) -> str:
        # A conversion error quotes the cell it failed on, so it is cleaned like a cell.
        # With the scoped cleaner it is always cleaned: the failing query may not have named the column.
        cleaner = cleaner or self.column_cleaner
        if not cleaner:
            return message
        try:
            return cleaner.clean_text(message)
        except Exception as error:
            logger.error("free-text cleaning failed error=%s", type(error).__name__)
            return "(details withheld because pseudogate could not clean the free text in them)"

    def _clean(self, result: Result, cleaner, only=None) -> Result:
        try:
            return cleaner.clean(result, only)
        except Exception as error:
            # Fail closed, and say only the error's class: its message may quote the text.
            logger.error("free-text cleaning failed error=%s", type(error).__name__)
            raise GatewayError(
                "The result was withheld because pseudogate could not clean the free text in it. "
                "Select fewer text columns, or ask the person running pseudogate to check it."
            ) from None

    def _checked(self, text: str) -> str:
        # The key never reaches the SQL text, so it cannot be in a result or error.
        # This stops a future bug from sending it anyway.
        if self.key.appears_in(text):
            logger.error("withheld a reply that contained the token key")
            raise GatewayError("The reply was withheld because it contained the server's token key.")
        return text


def _listed(column) -> str:
    how = {
        "name": ", detected by name",
        "values": ", detected by values",
        "strict": ", strict: not marked public",
    }.get(column.detected, "")
    return f"{column.name} ({column.kind}{how})"


def _cell(value) -> str:
    if value is None:
        text = "NULL"
    elif isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        text = value.isoformat()
    elif isinstance(value, decimal.Decimal):
        text = format(value, "f")
    elif isinstance(value, (bytes, bytearray, memoryview)):
        text = "0x" + bytes(value).hex()
    else:
        text = str(value)
    text = text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 3] + "..."


def _table(result: Result) -> str:
    if not result.columns:
        return "(no columns)"
    lines = [
        "| " + " | ".join(_cell(c) for c in result.columns) + " |",
        "| " + " | ".join("---" for _ in result.columns) + " |",
    ]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in result.rows]
    return "\n".join(lines)
