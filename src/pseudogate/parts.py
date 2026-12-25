"""Parts: a year or a 3-digit ZIP served beside a personal column's token, when the owner asks.

``parts:`` in pseudogate.yaml maps a column to a part, as ``customers.birth_date: year`` or
``customers.zip: zip3``. The column still comes back as its token; the part comes back under a
name of its own, ``birth_date_year`` or ``zip_zip3``, computed in the database by the SQL PHI
mode uses for the same changes (phi.py), so the stored value still never leaves it. A query
reads a part only by naming it: ``SELECT *`` leaves it out, so a table reads the same columns
whether or not it has one.

Of PHI mode's rules, the one for small ZIP areas applies: a 3-digit area that held 20,000 people
or fewer in the 2020 Census comes back as 000, and a test of a part for equality with one is
refused, as no row holds those digits. Years 90 or more years back are not grouped: a year part is a
whole number, so an age worked out from it is exact, where PHI mode's "1936 or earlier" is text
that no arithmetic can use. PHI mode serves no part, since each of its columns already comes back
as its own change.
"""

from __future__ import annotations

import logging
import re

from sqlglot import exp

from . import phi as phi_rules
from .catalog import Column, Table, ascii_lower
from .detect import ends_with, is_nested_type, is_text_type, name_words
from .labels import Label, labels_from_config

logger = logging.getLogger("pseudogate")

YEAR = "year"
ZIP3 = "zip3"
KINDS = (YEAR, ZIP3)
# What each part needs its column to hold, as a refusal and pseudogate check word it.
NEEDS = {YEAR: "a date or timestamp column", ZIP3: "a text or number column"}
# What each part holds, as list_tables and the answers name it.
HOLDS = {YEAR: "year", ZIP3: "first 3 ZIP digits"}
LIST_NOTE = (
    "Columns listed under parts hold the year or the first 3 ZIP digits of a token column, worked out in the "
    "database: read each one by name, as SELECT * leaves it out."
)
_THREE_DIGITS = re.compile(r"^[0-9]{3}$")


def check_part(value) -> str:
    if value not in KINDS:
        raise ValueError(f"a part must be {' or '.join(KINDS)}, not {value!r}")
    return value


def rules_from_config(parts: dict[str, str]) -> list[Label]:
    """The ``parts:`` entries as labels whose kind is the part, keyed like ``personal:``."""
    return labels_from_config(parts, "parts", check_part)


def fits(column: Column, part: str) -> bool:
    """Whether a column's type can give the part: a date or timestamp a year, text or a number a ZIP."""
    kind = phi_rules.type_class(column.type)
    if part == YEAR:
        return kind == "date"
    return kind == "number" or (is_text_type(column.type) and not is_nested_type(column.type))


def apply_parts(tables: list[Table], rules: list[Label]) -> None:
    """Give each column the part of the most specific rule that matches it, when its type fits."""
    for table in tables:
        for column in table.columns:
            matching = [rule for rule in rules if rule.matches(table, column.name)]
            if not matching:
                continue
            part = max(matching, key=lambda rule: rule.specificity).kind
            if fits(column, part):
                column.part = part


def problems(tables: list[Table], rules: list[Label]) -> list[str]:
    """Why each ``parts:`` entry serves nothing, or serves less than it names, in words that name
    tables, columns and types, never a value."""
    found = []
    for rule in rules:
        matched = [(table, column) for table in tables for column in table.columns if rule.matches(table, column.name)]
        if not matched:
            key = ".".join(name for name in (rule.schema, rule.table, rule.column) if name)
            found.append(f"parts: {key} matches no column, so it serves no part")
        for table, column in matched:
            name = f"{table.display_name}.{column.name}"
            part = max((r for r in rules if r.matches(table, column.name)), key=lambda r: r.specificity).kind
            if part != rule.kind:
                continue  # a more specific entry decides this column, and is reported on its own
            if not column.part:
                found.append(f"{name} is {column.type}, and a {part} part needs {NEEDS[part]}, so it serves none")
            elif column.hidden:
                found.append(f"{name} is hidden by its name, so it serves no part")
            elif column not in table.parts:
                found.append(
                    f"{table.display_name} already has a column named {column.part_name}, so {column.name}'s "
                    f"{part} part is not served"
                )
    return list(dict.fromkeys(found))


def log_parts(tables: list[Table], rules: list[Label]) -> None:
    """One startup line naming the parts served, and one warning for each entry that serves none."""
    served = [
        f"{table.display_name}.{column.part_name} ({column.part} of {column.name})"
        for table in tables
        for column in table.parts
    ]
    if served:
        logger.info("serving parts: %s", ", ".join(served))
    for problem in problems(tables, rules):
        logger.warning("%s", problem)


def sql(column: Column, value: exp.Expression) -> exp.Expression:
    """The part, computed in the database from the stored value: a whole-number year, or the
    first 3 ZIP digits as text, 000 for a small area."""
    if column.part == YEAR:
        return exp.Cast(this=phi_rules.year_of(value), to=exp.DataType.build("INT"))
    return phi_rules.zip3_of(value, phi_rules.type_class(column.type) == "number")


def listed(column: Column) -> str:
    """A served part as list_tables names it, such as birth_date_year (year of birth_date)."""
    return f"{column.part_name} ({HOLDS[column.part]} of {column.name})"


def describe(column: Column) -> str:
    """What a part comes back as, in words, for describe_table and serve-pg's column notes."""
    if column.part == YEAR:
        return f"year of {column.name}, a whole number; read it by name, as SELECT * leaves it out"
    return (
        f"first 3 ZIP digits of {column.name}, as text, with 000 where that area has 20,000 people or fewer; "
        "read it by name, as SELECT * leaves it out"
    )


def could_take(column: Column) -> str:
    """The part a column could serve if the owner listed it: year for a date or timestamp, zip3 for
    a text or number column named like a ZIP code; empty for any other."""
    if fits(column, YEAR):
        return YEAR
    if ends_with(name_words(column.name), phi_rules.ZIP_TERMS) and fits(column, ZIP3):
        return ZIP3
    return ""


def unlisted(table: Table, column: Column) -> str:
    """The name of the part a token column could serve that the owner has not listed under
    ``parts:``, such as birth_date_year, for schema's part-off: mark and the sentence saying how to
    turn it on; empty for any other column, and when the table already has that name, as listing
    the column would then serve nothing. PHI mode serves a date or ZIP column as its year or 3
    digits, never as a token, so it marks none."""
    if not column.kind or column.hidden or column.part:
        return ""
    part = could_take(column)
    return f"{column.name}_{part}" if part and not table.has_name(f"{column.name}_{part}") else ""


def off_note(columns: list[tuple[Table, Column]]) -> str:
    """The line schema ends with when it marks columns part-off:, naming the first as the example."""
    table, column = columns[0]
    part = could_take(column)
    holds = " or ".join(HOLDS[kind] for kind in KINDS if any(could_take(c) == kind for _, c in columns))
    return (
        f"part-off: the owner can serve the {holds} of a column marked part-off: beside its token, under the "
        f"name the mark gives and worked out in the database, by adding the column under parts: in "
        f"pseudogate.yaml, as {table.name}.{column.name}: {part}. It is not served now, so tell the user if the "
        "question needs it."
    )


def refusal_hint(table: Table | None, column: Column) -> str:
    """The sentence a refusal on a token column ends with: the part to use instead, or how the
    owner can turn one on. Empty when the column can take no part, when the table already has the
    name its part would take, and when its part is listed but not served, which pseudogate check
    explains."""
    if table is not None and column in table.parts:
        part = column.part_name
        if column.part == YEAR:
            return (
                f" For its year, use {part}, a whole number you can filter, group and compute on, as in "
                f"extract(year from current_date) - {part}."
            )
        return (
            f" For its first 3 ZIP digits, use {part}, text you can filter and group on; an area of 20,000 "
            "people or fewer comes back as 000."
        )
    if table is None or not unlisted(table, column):
        return ""
    return _turn_on(table, column, could_take(column))


def _turn_on(table: Table, column: Column, part: str) -> str:
    """The sentence saying how the owner turns on a part pseudogate does not serve yet."""
    return (
        f" pseudogate serves the {HOLDS[part]} of {column.name} beside its token as {column.name}_{part} "
        f"when the owner adds {table.name}.{column.name}: {part} under parts: in pseudogate.yaml; "
        "tell the user if the question needs it."
    )


def missing_answer(name: str, tables: list[Table]) -> str | None:
    """The answer when the database lacks a column a query names that is a part one of these
    tables serves, or None. A part is in a table's subquery only where a select list reading the
    table names it, so a CTE or subquery that reads the table with * does not have it."""
    folded = ascii_lower(name)
    for table in tables:
        for column in table.parts:
            if ascii_lower(column.part_name) != folded:
                continue
            return (
                f"The database rejected the query. {column.part_name} is the {HOLDS[column.part]} of {column.name} "
                f"in {table.display_name}, which only a SELECT that reads {table.display_name} and names "
                f"{column.part_name} has: SELECT * leaves it out, so a CTE or subquery that selects * from "
                f"{table.display_name} does not have it. Add it to that select list, as in "
                f"(SELECT *, {column.part_name} FROM {table.name})."
            )
    return None


def unserved_hint(name: str, tables: list[Table]) -> str:
    """The sentence a missing-column answer ends with when the name is the part a token column of
    these tables could serve, which the owner has not listed under ``parts:``; empty otherwise."""
    folded = ascii_lower(name)
    for table in tables:
        for column in table.columns:
            if ascii_lower(unlisted(table, column)) == folded:
                return _turn_on(table, column, could_take(column))
    return ""


def small_area_refusal(part: Column, literal: str) -> str | None:
    """The refusal for testing a ZIP part with =, <> or IN against a 3-digit area it never holds, or None.

    Such an area held 20,000 people or fewer, so its rows hold 000: = would match none of them and
    <> would leave them all in.
    """
    if part.part != ZIP3 or not _THREE_DIGITS.match(literal) or literal == "000":
        return None
    if literal in phi_rules.large_zip_areas():
        return None
    return (
        f"{part.part_name} never holds '{literal}': a 3-digit ZIP area that held 20,000 people or fewer in the "
        f"2020 Census comes back as '000', so a test against '{literal}' cannot pick out that area's rows. "
        f"Compare {part.part_name} with '000' to count those areas together."
    )


def type_name(part: str, dialect: str) -> str:
    """The type a part comes back as, spelled as the database spells its own types in schema."""
    if part == YEAR:
        return {"duckdb": "INTEGER", "postgres": "integer", "mysql": "bigint", "bigquery": "INT64"}[dialect]
    return {"duckdb": "VARCHAR", "postgres": "text", "mysql": "varchar", "bigquery": "STRING"}[dialect]
