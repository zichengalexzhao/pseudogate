"""Short value lists and date ranges for the schema tool, read in the database after startup.

A text column with at most MAX_VALUES distinct values, each at most MAX_VALUE_CHARS characters,
shows them as values:a|b|c, and a date or timestamp column shows range:first..last, so an agent
writes status = 'shipped' rather than 'Shipped' and knows where the data ends.

Only a column whose values come back as stored gets one: never a token, text cleaned in this
process, or a column PHI mode changes. Each hint is one query, run in a background thread once
the value scan has decided which columns are personal, so startup never waits for them. Nothing
is saved: every start reads them again.
"""

from __future__ import annotations

import datetime
import logging
import re
import threading
from dataclasses import dataclass

from sqlglot import exp

from . import phi as phi_rules
from .catalog import Catalog, Column, Table
from .detect import is_nested_type, is_text_type

logger = logging.getLogger("pseudogate")

MAX_VALUES = 12
MAX_VALUE_CHARS = 40
VALUES = "values"
RANGE = "range"
# A value of these characters is shown bare; any other is quoted as an SQL string, so a space,
# comma or bar inside it cannot read as the end of the value or of the column.
_PLAIN = re.compile(r"[\w.-]+")


@dataclass(frozen=True)
class Hint:
    kind: str  # VALUES or RANGE
    parts: tuple[str, ...]  # the values in sorted order, or the first and last moment

    @property
    def text(self) -> str:
        if self.kind == VALUES:
            return "values:" + "|".join(_shown(value) for value in self.parts)
        return f"range:{self.parts[0]}..{self.parts[1]}"


def shape(column: Column, phi: bool) -> str | None:
    """VALUES or RANGE for a column whose values come back as stored, else None.

    In PHI mode that is a column listed as public or one PHI mode leaves unchanged.
    """
    if column.kind or column.clean_text or column.hidden:
        return None
    if phi and column.change not in (phi_rules.PUBLIC, phi_rules.VALUE):
        return None
    if is_text_type(column.type) and not is_nested_type(column.type):
        return VALUES
    if phi_rules.type_class(column.type) == "date":
        return RANGE
    return None


def hint_query(catalog: Catalog, table: Table, column: Column, kind: str) -> tuple[str, int]:
    """The SQL that reads a column's hint, and how many rows of it to fetch."""
    value = exp.column(column.name, quoted=True)
    ref = catalog.table_ref(table)
    if kind == VALUES:
        # Each value cut one character past the longest a hint shows: a longer value then shows
        # as too long, and no long cell reaches memory. One value more than a hint shows says
        # there are too many.
        cut = exp.Substring(this=value, start=exp.Literal.number(1), length=exp.Literal.number(MAX_VALUE_CHARS + 1))
        query = exp.select(cut).distinct().from_(ref).where(exp.Not(this=exp.Is(this=value.copy(), expression=exp.Null())))
        return query.limit(MAX_VALUES + 1).sql(dialect=catalog.dialect), MAX_VALUES + 1
    query = exp.select(exp.Min(this=value), exp.Max(this=value.copy())).from_(ref)
    return query.sql(dialect=catalog.dialect), 1


def read_hint(kind: str, rows: list[tuple]) -> Hint | None:
    """The hint the query's rows give, or None when the column has none."""
    if kind == VALUES:
        values = [row[0] for row in rows]
        if not values or len(values) > MAX_VALUES:
            return None
        # A line break or other unprintable character would break schema's one line per table.
        if any(not isinstance(v, str) or len(v) > MAX_VALUE_CHARS or not v.isprintable() for v in values):
            return None
        return Hint(VALUES, tuple(sorted(values)))
    first, last = rows[0] if rows else (None, None)
    if first is None or last is None:
        return None
    return Hint(RANGE, (_moment(first), _moment(last)))


class ValueHints:
    """Every table's hints, read once in the background. A table has none until all of its are read."""

    def __init__(self, backend, catalog: Catalog, *, phi: bool = False):
        self._backend = backend
        self._catalog = catalog
        self._phi = phi
        self._lock = threading.Lock()
        self._ready: dict[str, dict[str, Hint]] = {}
        self._done = threading.Event()
        self._stopped = threading.Event()

    def start(self) -> None:
        """Read the hints in a thread of their own. With a value scan, pass ``run`` to its start
        instead, so they are read once it has decided which columns are personal."""
        threading.Thread(target=self.run, name="pseudogate-value-hints", daemon=True).start()

    def get(self, table: Table) -> dict[str, Hint] | None:
        """Each column's hint, by column name, once the table's hints are all read; None until then."""
        with self._lock:
            return self._ready.get(table.display_name)

    def join(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def stop(self) -> None:
        """Read no further hint: call it before closing the backend."""
        self._stopped.set()

    def run(self) -> None:
        count = 0
        try:
            for table in self._catalog.tables:
                found = {}
                for column in table.columns:
                    if self._stopped.is_set():
                        return
                    hint = self._read(table, column)
                    if hint is not None:
                        found[column.name] = hint
                with self._lock:
                    self._ready[table.display_name] = found
                count += len(found)
        finally:
            self._backend.end_hints()
            self._done.set()
        logger.info("value hints read for %d columns", count)

    def _read(self, table: Table, column: Column) -> Hint | None:
        kind = shape(column, self._phi)
        if kind is None:
            return None
        name = f"{table.display_name}.{column.name}"
        try:
            sql, rows = hint_query(self._catalog, table, column, kind)
            found = self._backend.hint_rows(sql, rows)
        except Exception as error:
            # A hint is optional: the column goes without one. Only the error's class is logged,
            # as the database's message can quote a value. A query that a closing backend ends
            # is no fault of the column, so it goes unlogged.
            if not self._stopped.is_set():
                logger.info("no value hint for %s: %s", name, type(error).__name__)
            return None
        if found is None:
            logger.info("no value hint for %s: its dry run reads more than hints may", name)
            return None
        return read_hint(kind, found)


def _shown(value: str) -> str:
    return value if _PLAIN.fullmatch(value) else "'" + value.replace("'", "''") + "'"


def _moment(value) -> str:
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return str(value)
