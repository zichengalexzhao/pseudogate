"""PHI mode's startup warnings about what can single out one person.

PHI mode changes each column on its own (phi.py) and sets no minimum group size. A query that
filters a small table, or filters on a column whose values differ in nearly every row, can
narrow to one person and read the rest of that person's row. At every start in PHI mode, once
the value scan's checks end, this counts in the database:

- the rows of each served table, up to FEW_ROWS: a table with fewer gets a warning;
- the different values of each column listed under ``public:`` among the table's first
  phi.NUMBER_SAMPLE_ROWS rows: a column whose values are at least phi.NEAR_UNIQUE different
  gets a warning, worded for one whose values are all different.

A number column served as stored is not counted here: the value scan already warns about one
whose values differ in nearly every row (phi.measure_warning). Each count is one query on the
connection schema hints use, under their time and byte limits, so an agent's query never waits
behind it. Only counts leave the database, and the warnings name tables and columns, never a
value. Nothing is saved, since a table's size changes, and nothing is refused or hidden.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp

from . import phi
from .catalog import Catalog, Column, Table

logger = logging.getLogger("pseudogate")

# CMS's cell size suppression policy shows no count from 1 to 10. Every group of rows a query can
# pick from a table under 11 rows is a count that policy hides.
FEW_ROWS = 11


@dataclass(frozen=True)
class Finding:
    text: str
    tables: tuple[str, ...] = ()  # the small tables' display names
    column: str | None = None  # table.column, for a column listed under public:


def small_tables_warning(tables: list[str]) -> str:
    if len(tables) == 1:
        has, which = f"{tables[0]} has", "it"
    else:
        has, which = f"{', '.join(tables)} each have", "one of them"
    return (
        f"{has} fewer than {FEW_ROWS} rows, so a query that filters on one or two columns of {which} can single out "
        "one person and read the rest of that person's row; PHI mode changes each column on its own and sets no "
        "minimum group size"
    )


def public_warning(column: str, every: bool) -> str:
    share = "every" if every else "nearly every"
    return f"{column} is listed under public:, and {share} value read from it is different, so one value can single out one person"


def rows_sql(catalog: Catalog, table: Table) -> str:
    """Counts the table's rows up to FEW_ROWS, reading no column."""
    first = exp.select(exp.Literal.number(1).as_("one")).from_(catalog.table_ref(table)).limit(FEW_ROWS)
    return exp.select(exp.Count(this=exp.Star())).from_(first.subquery("first_rows")).sql(dialect=catalog.dialect)


def values_sql(catalog: Catalog, table: Table, column: Column) -> str:
    """Counts a column's values that are not NULL, and how many of them are different, in the table's first rows."""
    value = exp.column(column.name, quoted=True)
    first = exp.select(value).from_(catalog.table_ref(table)).limit(phi.NUMBER_SAMPLE_ROWS)
    counts = exp.select(exp.Count(this=value.copy()), exp.Count(this=exp.Distinct(expressions=[value.copy()])))
    return counts.from_(first.subquery("first_rows")).sql(dialect=catalog.dialect)


def check(backend, catalog: Catalog, stopped: Callable[[], bool]) -> list[Finding]:
    """Count, log and return the findings; stop before the next query once ``stopped()`` is true."""
    small: list[str] = []
    public: list[Finding] = []
    try:
        for table in catalog.tables:
            if stopped():
                break
            name = table.display_name
            counted = _count(backend, rows_sql(catalog, table), f"the rows of {name}", stopped)
            if counted is not None and 0 < counted[0] < FEW_ROWS:
                small.append(name)
            for column in table.columns:
                if column.change != phi.PUBLIC or stopped():
                    continue
                full = f"{name}.{column.name}"
                counted = _count(backend, values_sql(catalog, table, column), f"the values of {full}", stopped)
                if counted is None:
                    continue
                values, different = counted
                if values and different >= phi.NEAR_UNIQUE * values:
                    public.append(Finding(public_warning(full, different == values), column=full))
    finally:
        backend.end_hints()
    found = ([Finding(small_tables_warning(small), tables=tuple(small))] if small else []) + public
    for finding in found:
        logger.warning("PHI mode: %s", finding.text)
    return found


def _count(backend, sql: str, what: str, stopped: Callable[[], bool]) -> tuple | None:
    try:
        rows = backend.hint_rows(sql, 1)
    except Exception as error:
        # Only the error's class: the database's message can quote a value. A query that a
        # closing backend ends is no fault of the table, so it goes unlogged.
        if not stopped():
            logger.info("PHI mode could not count %s: %s", what, type(error).__name__)
        return None
    if not rows:
        logger.info("PHI mode could not count %s: its dry run reads more than schema hints may", what)
        return None
    return tuple(int(cell or 0) for cell in rows[0])
