"""The three agent tools, as plain methods that return short text."""

from __future__ import annotations

import datetime
import decimal
import logging
import time

from .backends import DatabaseError, Result, human_bytes
from .catalog import Catalog
from .rewrite import DIALECT_NAMES, Refused, rewrite
from .tokens import TokenKey

logger = logging.getLogger("pseudogate")

MAX_CELL_CHARS = 200
SAMPLE_ROWS = 3


class GatewayError(Exception):
    """A refusal or database error, worded for the agent."""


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
    ):
        self.backend = backend
        self.catalog = catalog
        self.key = key
        self.max_rows = max_rows
        self.allow_functions = frozenset(name.lower() for name in allow_functions)
        self.cleaner = cleaner

    def list_tables(self) -> str:
        lines = [
            f"Tables you can read ({DIALECT_NAMES[self.catalog.dialect]}). "
            "Columns marked as tokens come back as stable tokens such as EMAIL_0123456789abcdef: "
            "the same value always gives the same token, so you can join, group and count on them."
        ]
        for table in self.catalog.tables:
            line = f"- {table.display_name} ({len(table.columns)} columns)"
            if table.personal:
                line += "; tokens: " + ", ".join(_listed(column) for column in table.columns if column.kind)
            if table.description:
                line += f". {table.description}"
            lines.append(line)
        logger.info("list_tables ok tables=%d", len(self.catalog.tables))
        return self._checked("\n".join(lines))

    def describe_table(self, table: str) -> str:
        found = self.catalog.find(table)
        if found is None:
            logger.info("describe_table refused reason=unknown-table")
            raise GatewayError(f"Table {table} is not available. Call list_tables to see the tables you can read.")
        lines = [f"{found.display_name}" + (f": {found.description}" if found.description else "")]
        lines.append("| column | type | comes back as | description |")
        lines.append("| --- | --- | --- | --- |")
        for column in found.columns:
            shown = f"token {column.kind}_..." if column.kind else "value"
            lines.append(f"| {column.name} | {column.type} | {shown} | {_cell(column.description)} |")
        ref = self.catalog.table_ref(found).sql(dialect=self.catalog.dialect)
        result = self._run(f"SELECT * FROM {ref} LIMIT {SAMPLE_ROWS}", "describe_table")
        lines += ["", "Sample rows (personal columns already tokenized):", _table(result)]
        return self._checked("\n".join(lines))

    def run_query(self, sql: str) -> str:
        result = self._run(sql, "run_query")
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

    def _run(self, sql: str, tool: str) -> Result:
        started = time.monotonic()
        try:
            query = rewrite(sql, self.catalog, max_rows=self.max_rows, allow_functions=self.allow_functions)
            result = self.backend.execute(query, self.key, self.max_rows)
            if self.cleaner:
                result = self._clean(result)
        except Refused as refusal:
            logger.info("%s refused reason=%s", tool, refusal.reason)
            raise GatewayError(self._checked(refusal.message)) from None
        except DatabaseError as error:
            logger.info("%s database-error", tool)
            raise GatewayError(self._checked(f"The database rejected the query: {self._clean_error(str(error))}")) from None
        logger.info(
            "%s ok rows=%d cut=%s tables=%s ms=%d",
            tool,
            len(result.rows),
            "yes" if result.truncated else "no",
            ",".join(t.display_name for t in query.tables),
            (time.monotonic() - started) * 1000,
        )
        return result

    def _clean_error(self, message: str) -> str:
        # A conversion error quotes the cell it failed on, so it is cleaned like a cell.
        if not self.cleaner:
            return message
        try:
            return self.cleaner.clean_text(message)
        except Exception as error:
            logger.error("free-text cleaning failed error=%s", type(error).__name__)
            return "(details withheld because pseudogate could not clean the free text in them)"

    def _clean(self, result: Result) -> Result:
        try:
            return self.cleaner.clean(result)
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
    how = {"name": ", detected by name", "strict": ", strict: not marked public"}.get(column.detected, "")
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
