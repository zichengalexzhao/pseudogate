"""Row-free projections for the trusted PostgreSQL editor, not legacy audit entries."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Iterable
from pathlib import Path
from threading import Lock

from sqlglot import Dialect
from sqlglot.errors import TokenError
from sqlglot.tokens import TokenType

from .audit import Entry
from .catalog import Catalog, Column, Table
from .detect import holds_text
from .fakes import has_token


class ReceiptUnavailable(ValueError):
    pass


class ReceiptLog:
    # One writer process owns the file. Its sessions serialize appends and short-write
    # rollbacks so an incomplete record cannot damage the next one.
    _lock = Lock()

    def __init__(self, path: str | Path):
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("The receipt log must be a regular file.")
        except BaseException:
            os.close(fd)
            raise
        self._fd: int | None = fd

    def write_event(self, event: dict) -> None:
        self._append({key: event[key] for key in ("kind", "operation", "link", "receipt", "failure") if key in event})

    def _append(self, fields: dict) -> None:
        line = (json.dumps(fields, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        with self._lock:
            fd = self._fd
            if fd is None:
                raise ValueError("The receipt log is closed.")
            size = os.lseek(fd, 0, os.SEEK_END)
            if size:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    raise OSError("The receipt log ends in an incomplete record.")
            # No buffered retry can turn a withheld reply into a later successful receipt.
            if os.write(fd, line) != len(line):
                os.ftruncate(fd, size)
                raise OSError("The receipt log write was incomplete.")

    def close(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
            if fd is not None:
                os.close(fd)


def _identifier(value: str) -> str:
    # These come from the configured PostgreSQL catalog, never FROM items, aliases or error text.
    # Keep exact case, dots and quotes, but do not export free-form, control or token-shaped names.
    if not re.fullmatch(r'[\w ."-]+', value) or not value.strip() or has_token(value):
        raise ReceiptUnavailable("Catalog metadata could not be vetted.")
    return value


def _table(table: Table) -> dict:
    return {"schema": _identifier(table.schema), "table": _identifier(table.name)}


def _catalog_protection(column: Column, clean_text: bool) -> str:
    if column.kind:
        return "token"
    if column.clean_text or (clean_text and holds_text(column.type)):
        return "clean"
    return "as_configured"


def catalog_tables(catalog: Catalog, *, clean_text: bool) -> list[dict]:
    return [
        {"table": _table(table), "columns": [
            {"name": _identifier(column.name), "type": _identifier(column.type),
             "protection": _catalog_protection(column, clean_text)}
            for column in table.columns if not column.hidden
        ]}
        for table in catalog.tables
    ]


# Never emit token.text. Even a parsed identifier, type, alias or function name can carry data.
# The prefix makes a display non-executable even when the shape has no hidden values.
_SHAPE = {kind: kind.name.replace("_", " ") for kind in (
    TokenType.SELECT, TokenType.FROM, TokenType.WHERE, TokenType.WITH,
    TokenType.DISTINCT, TokenType.GROUP_BY, TokenType.HAVING, TokenType.ORDER_BY,
    TokenType.LIMIT, TokenType.OFFSET, TokenType.JOIN, TokenType.INNER, TokenType.OUTER,
    TokenType.LEFT, TokenType.RIGHT, TokenType.FULL, TokenType.CROSS, TokenType.ON,
    TokenType.AND, TokenType.OR, TokenType.NOT, TokenType.IS, TokenType.IN,
    TokenType.LIKE, TokenType.ILIKE, TokenType.UNION, TokenType.INTERSECT, TokenType.EXCEPT,
    TokenType.CASE, TokenType.WHEN, TokenType.THEN, TokenType.ELSE, TokenType.END,
    TokenType.ASC, TokenType.DESC,
)} | {
    TokenType.L_PAREN: "(", TokenType.R_PAREN: ")", TokenType.COMMA: ",",
    TokenType.ALIAS: "AS", TokenType.DOT: ".", TokenType.STAR: "*", TokenType.EQ: "=", TokenType.NEQ: "<>",
    TokenType.GT: ">", TokenType.GTE: ">=", TokenType.LT: "<", TokenType.LTE: "<=",
    TokenType.PLUS: "+", TokenType.DASH: "-", TokenType.SLASH: "/",
}


def _sql_shape(sql: str) -> str | None:
    if len(sql) > 32_768:
        return None
    try:
        tokens = Dialect.get_or_raise("postgres").tokenize(sql)
    except TokenError:
        return None
    if not tokens:
        return None
    return "SQL shape: " + " ".join(_SHAPE.get(token.token_type, "?") for token in tokens)


def _available(value: object) -> dict:
    return {"state": "available", "value": value}


def _unavailable(reason: str) -> dict:
    return {"state": "unavailable", "reason": reason}


def _references(pairs: Iterable[tuple[Table, Column]]) -> Iterable[tuple[dict, Column]]:
    for table, column in pairs:
        if column.hidden or not any(column is member for member in table.columns):
            raise ReceiptUnavailable("Column metadata could not be vetted.")
        yield {"table": _table(table), "column": _identifier(column.name)}, column


def make_receipt(entry: Entry, *, catalog: bool, code: str | None, cleans_all_text: bool) -> dict:
    outcome = (
        "ok" if code is None else "cancelled" if code == "cancelled"
        else "withheld" if code == "protection_unavailable" or entry.outcome == "withheld"
        else "refused" if code in ("read_only", "invalid_sql", "unknown_table") or entry.outcome == "refused"
        else "error"
    )
    receipt = {
        "kind": "metadata" if catalog else "query", "outcome": outcome,
        "requested_sql": _unavailable("not_applicable"), "executed_sql": _unavailable("not_applicable"),
        "accessed_tables": _unavailable("not_reported"), "accessed_columns": _unavailable("not_reported"),
        "protections": _unavailable("not_reported"), "row_count": _unavailable("not_applicable"),
        "truncated": _unavailable("not_applicable"), "elapsed_ms": _available(round((time.monotonic() - entry.started) * 1000)),
        "bytes_scanned": _unavailable("unsupported"), "cost": _unavailable("unsupported"),
    }
    if catalog:
        return receipt
    if entry.executions is None:
        raise ReceiptUnavailable("Execution observations are missing.")
    if entry.tool == "run_query":
        requested = _sql_shape(entry.sql) if entry.sql is not None and entry.query is not None else None
        receipt["requested_sql"] = _available(requested) if requested is not None else _unavailable("withheld")
    if not entry.executions:
        for key in ("accessed_tables", "accessed_columns", "protections"):
            receipt[key] = _available([])
    elif all(completed for _, completed in entry.executions):
        # Postgres records grouping additions in log_sql, whose literal substitutions preserve SQL shape.
        executed = [_sql_shape(query.log_sql or query.sql) for query, _ in entry.executions]
        receipt["executed_sql"] = _available(executed) if all(executed) else _unavailable("withheld")
        if len(entry.executions) == 1:
            query = entry.executions[0][0]
            if query.observed_columns is not None and not query.searches:
                columns = list(_references(query.observed_columns))
                receipt["accessed_tables"] = _available([_table(table) for table in query.tables])
                receipt["accessed_columns"] = _available([ref for ref, _ in columns])
                if not cleans_all_text and query.text_columns == frozenset():
                    receipt["protections"] = _available(
                        [{**ref, "method": "token"} for ref, column in columns if column.kind]
                    )
    else:
        # A driver call that failed does not confirm that a statement reached PostgreSQL.
        receipt["executed_sql"] = _unavailable("not_reported")
    if outcome == "ok":
        result = entry.result
        if result is None or not entry.executions or not entry.executions[-1][1]:
            raise ReceiptUnavailable("A successful read has no completed execution.")
        receipt["row_count"] = _available(len(result.rows))
        receipt["truncated"] = _available(result.truncated)
        if result.bytes_scanned is not None:
            receipt["bytes_scanned"] = _available(result.bytes_scanned)
    return receipt
