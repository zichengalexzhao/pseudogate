"""Parts: a year, a 3-digit ZIP or an email domain served beside a personal column's token, when the owner asks.

``parts:`` in pseudogate.yaml maps a column to a part, as ``customers.birth_date: year``,
``customers.zip: zip3`` or ``customers.email: domain``. The column still comes back as its token;
the part comes back under a name of its own, ``birth_date_year``, ``zip_zip3`` or
``email_domain``, computed in the database, so the stored value still never leaves it: a year or
ZIP part by the SQL PHI mode uses for the same changes (phi.py), a domain by the SQL here. A query
reads a part only by naming it: ``SELECT *`` leaves it out, so a table reads the same columns
whether or not it has one.

Of PHI mode's rules, the one for small ZIP areas applies: a 3-digit area that held 20,000 people
or fewer in the 2020 Census comes back as 000, and a test of a part for equality with one is
refused, as no row holds those digits. A domain has a rule of the same kind: one that fewer than
the configured minimum of different addresses in the table share comes back as other, and
a test for equality with a domain the part does not hold is refused, whether no address or
a few have it. Years 90 or more years back are not grouped: a year part is a whole number, so
an age worked out from it is exact, where PHI mode's
"1936 or earlier" is text that no arithmetic can use. PHI mode serves no part, since each of its
columns already comes back as its own change.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from sqlglot import exp

from . import phi as phi_rules
from .catalog import DEFAULT_PARTS_MIN_ROWS, Column, Table, ascii_lower
from .detect import ends_with, is_nested_type, is_text_type, name_words
from .labels import Label, labels_from_config

logger = logging.getLogger("pseudogate")

YEAR = "year"
ZIP3 = "zip3"
DOMAIN = "domain"
KINDS = (YEAR, ZIP3, DOMAIN)
KIND_LIST = "year, zip3 or domain"  # KINDS, as a config error names them
# What each part needs its column to hold, as a refusal and pseudogate check word it.
NEEDS = {YEAR: "a date or timestamp column", ZIP3: "a text or number column", DOMAIN: "a text column"}
# What each part holds, as list_tables and the answers name it.
HOLDS = {YEAR: "year", ZIP3: "first 3 ZIP digits", DOMAIN: "email domain"}
LIST_NOTE = (
    "Columns listed under parts hold the year, the first 3 ZIP digits or the email domain of a token column, "
    "worked out in the database: read each one by name, as SELECT * leaves it out."
)
# The token kind of a column schema offers a domain part for.
EMAIL_KIND = "EMAIL"
# No address can have it as its domain, since a domain on the internet holds a dot.
OTHER = "other"
_THREE_DIGITS = re.compile(r"^[0-9]{3}$")


def check_part(value) -> str:
    if value not in KINDS:
        raise ValueError(f"a part must be {KIND_LIST}, not {value!r}")
    return value


def rules_from_config(parts: dict[str, str]) -> list[Label]:
    """The ``parts:`` entries as labels whose kind is the part, keyed like ``personal:``."""
    return labels_from_config(parts, "parts", check_part)


def fits(column: Column, part: str) -> bool:
    """Whether a column's type can give the part: a date or timestamp a year, text or a number a
    ZIP, text a domain."""
    kind = phi_rules.type_class(column.type)
    if part == YEAR:
        return kind == "date"
    text = is_text_type(column.type) and not is_nested_type(column.type)
    if part == DOMAIN:
        return text
    return kind == "number" or text


def apply_parts(tables: list[Table], rules: list[Label], *, min_rows: int = DEFAULT_PARTS_MIN_ROWS) -> None:
    """Give each column the part of the most specific rule that matches it, when its type fits."""
    for table in tables:
        for column in table.columns:
            matching = [rule for rule in rules if rule.matches(table, column.name)]
            if not matching:
                continue
            part = max(matching, key=lambda rule: rule.specificity).kind
            if fits(column, part):
                column.part = part
                if part == DOMAIN:
                    column.part_min_rows = min_rows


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
            elif part == DOMAIN and not column.kind:
                found.append(f"{name} does not serve tokens, so it serves no domain part")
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


def sql(
    column: Column, value: exp.Expression, dialect: str, *, sampled_from: exp.Table | None = None,
) -> exp.Expression:
    """The part, computed in the database from the stored value: a whole-number year, the first 3
    ZIP digits as text, 000 for a small area, or the email domain as text, other for a small one."""
    if column.part == YEAR:
        return exp.Cast(this=phi_rules.year_of(value, dialect), to=exp.DataType.build("INT"))
    if column.part == DOMAIN:
        if sampled_from is not None:
            domain = domain_of(value, dialect)
            held = exp.In(this=domain.copy(), query=qualified_domains(column, sampled_from, dialect).subquery())
            return _domain_part(domain, held, dialect)
        return _domain(value, dialect, column.part_min_rows)
    return phi_rules.zip3_of(value, phi_rules.type_class(column.type) == "number")


def _address(value: exp.Expression) -> exp.Expression:
    return exp.Lower(this=exp.Trim(this=exp.Cast(this=value, to=exp.DataType.build("TEXT"))))


def domain_of(value: exp.Expression, dialect: str) -> exp.Expression:
    """Only DNS-style domains of addresses count. The last @ can follow a quoted local part."""
    if dialect == "sqlite":
        return exp.Anonymous(this="pseudogate_domain", expressions=[value])
    address = _address(value)
    chars = "[:alnum:]" if dialect == "postgres" else r"\p{L}\p{N}"
    label_middle = "*" if dialect == "duckdb" else "{0,61}"
    label = f"[{chars}]([{chars}-]{label_middle}[{chars}])?"
    atom = f"[{chars}!#$%&'*+/=?^_`{{|}}~-]+"
    local = rf'({atom}(\.{atom})*|"([^"\\[:cntrl:]]|\\[^[:cntrl:]])+")'
    end = r"\Z" if dialect == "postgres" else r"\z"
    pattern = exp.Literal.string(rf"^{local}@({label}\.)+{label}{end}")
    if dialect == "mysql":
        # MariaDB has REGEXP_INSTR but not MySQL's REGEXP_LIKE.
        valid = exp.GT(this=exp.Anonymous(this="REGEXP_INSTR", expressions=[address.copy(), pattern]),
                       expression=exp.Literal.number(0))
    else:
        valid = exp.RegexpLike(this=address.copy(), expression=pattern)
    backwards = exp.Reverse(this=address)
    at = exp.StrPosition(this=backwards.copy(), substr=exp.Literal.string("@"))
    before_at = exp.Sub(this=at, expression=exp.Literal.number(1))
    domain = exp.Reverse(this=exp.Substring(
        this=backwards, start=exp.Literal.number(1), length=before_at,
    ))
    if dialect == "duckdb":
        # Repeating the Unicode character class 61 times slows DuckDB's regex engine. Check the
        # same 63-character limit separately on each label, after isolating the domain.
        too_long = exp.RegexpLike(this=domain.copy(), expression=exp.Literal.string(r"(?:^|\.)[^.]{64}"))
        valid = exp.And(this=valid, expression=exp.Not(this=too_long))
    return exp.Case().when(valid, domain)


def _domain(value: exp.Expression, dialect: str, minimum: int) -> exp.Expression:
    """The domain, or OTHER where fewer than the configured minimum of different addresses in the table share it.

    The count is the two dense ranks of the address within its domain, one in each direction,
    which together give the number of different addresses on every database pseudogate serves,
    where COUNT(DISTINCT ...) OVER is not. Windows in the table's own subquery count every row the
    table holds, not the rows a query's filter keeps, so a filter cannot shrink a domain below the
    count. Both are partitioned and ordered by md5, so a case- or accent-blind collation, as MySQL's
    default is, cannot count two domains as one and serve the smaller.
    """
    domain = domain_of(value, dialect)

    def rank(descending: bool) -> exp.Expression:
        order = exp.Ordered(this=exp.MD5(this=_address(value.copy())), desc=descending)
        return exp.Window(
            this=exp.DenseRank(), partition_by=[exp.MD5(this=domain.copy())], order=exp.Order(expressions=[order])
        )

    addresses = exp.Sub(this=exp.Add(this=rank(False), expression=rank(True)), expression=exp.Literal.number(1))
    return _domain_part(domain, exp.GTE(this=addresses, expression=exp.Literal.number(minimum)), dialect)


def qualified_domains(column: Column, source: exp.Table, dialect: str) -> exp.Select:
    """Count over the unsampled source so a sample cannot redefine which domains are common."""
    value = exp.column(column.name, quoted=True)
    domain = domain_of(value.copy(), dialect)
    count = exp.Count(this=exp.Distinct(expressions=[_address(value)]))
    return (exp.select(domain.copy()).from_(source.copy())
            .where(exp.Not(this=exp.Is(this=domain.copy(), expression=exp.Null())))
            .group_by(domain).having(exp.GTE(this=count, expression=exp.Literal.number(column.part_min_rows))))


def _domain_part(domain: exp.Expression, held: exp.Expression, dialect: str) -> exp.Expression:
    part = (exp.Case().when(exp.Is(this=domain.copy(), expression=exp.Null()), exp.Null())
            .when(held, domain).else_(exp.Literal.string(OTHER)))
    if dialect == "mysql":
        # Keep the wire type text while making both domain reads compare accents exactly.
        text = exp.DataType(this=exp.DType.CHARACTER_SET, kind=exp.var("utf8mb4"))
        return exp.Collate(this=exp.Cast(this=part, to=text), expression=exp.var("utf8mb4_bin"))
    return part


def listed(column: Column) -> str:
    """A served part as list_tables names it, such as birth_date_year (year of birth_date)."""
    return f"{column.part_name} ({HOLDS[column.part]} of {column.name})"


def describe(column: Column) -> str:
    """What a part comes back as, in words, for describe_table and serve-pg's column notes."""
    if column.part == YEAR:
        return f"year of {column.name}, a whole number; read it by name, as SELECT * leaves it out"
    if column.part == DOMAIN:
        return (
            f"email domain of {column.name}, the text after its last @ in lowercase, with {OTHER} where fewer than "
            f"{column.part_min_rows} different addresses in the table share that domain; read it by name, as SELECT * "
            "leaves it out"
        )
    return (
        f"first 3 ZIP digits of {column.name}, as text, with 000 where that area has 20,000 people or fewer; "
        "read it by name, as SELECT * leaves it out"
    )


def could_take(column: Column) -> str:
    """The part a column could serve if the owner listed it: year for a date or timestamp, zip3 for
    a text or number column named like a ZIP code, domain for a text column of email tokens; empty
    for any other."""
    if fits(column, YEAR):
        return YEAR
    if ends_with(name_words(column.name), phi_rules.ZIP_TERMS) and fits(column, ZIP3):
        return ZIP3
    if column.kind == EMAIL_KIND and fits(column, DOMAIN):
        return DOMAIN
    return ""


def unlisted(table: Table, column: Column) -> str:
    """The name of the part a token column could serve that the owner has not listed under
    ``parts:``, such as birth_date_year, for schema's part-off: mark and the sentence saying how to
    turn it on; empty for any other column, and when the table already has that name, as listing
    the column would then serve nothing. PHI mode serves no part, so a column with a PHI mode
    change, an email's stand-in among them, gets none."""
    if not column.kind or column.hidden or column.part or column.change:
        return ""
    part = could_take(column)
    return f"{column.name}_{part}" if part and not table.has_name(f"{column.name}_{part}") else ""


def _config_key(table: Table, column: Column, tables: Sequence[Table]) -> str:
    ambiguous = any(t is not table and ascii_lower(t.name) == ascii_lower(table.name) for t in tables)
    return f"{table.display_name if ambiguous else table.name}.{column.name}"


def off_note(columns: list[tuple[Table, Column]], tables: Sequence[Table] = ()) -> str:
    """The line schema ends with when it marks columns part-off:, naming the first column of each
    part as its example, as an agent asked for an email domain stops at a line that names only a year."""
    examples = {}
    for table, column in columns:
        examples.setdefault(could_take(column), _config_key(table, column, tables))
    kinds = [kind for kind in KINDS if kind in examples]
    holds = _either([HOLDS[kind] for kind in kinds])
    named = _either([f"{examples[kind]}: {kind}" for kind in kinds])
    return (
        f"part-off: the owner can serve the {holds} of a column marked part-off: beside its token, under the "
        f"name the mark gives and worked out in the database, by adding the column under parts: in "
        f"pseudogate.yaml, as {named}. It is not served now, so tell the user if the question needs it."
    )


def _either(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def refusal_hint(table: Table | None, column: Column, tables: Sequence[Table] = ()) -> str:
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
        if column.part == DOMAIN:
            return (
                f" For its email domain, use {part}, lowercase text you can filter and group on; a domain that "
                f"fewer than {column.part_min_rows} different addresses in {table.display_name} share comes back as '{OTHER}'."
            )
        return (
            f" For its first 3 ZIP digits, use {part}, text you can filter and group on; an area of 20,000 "
            "people or fewer comes back as 000."
        )
    if table is None or not unlisted(table, column):
        return ""
    return _turn_on(table, column, could_take(column), tables)


def _turn_on(table: Table, column: Column, part: str, tables: Sequence[Table]) -> str:
    """The sentence saying how the owner turns on a part pseudogate does not serve yet."""
    return (
        f" pseudogate serves the {HOLDS[part]} of {column.name} beside its token as {column.name}_{part} "
        f"when the owner adds {_config_key(table, column, tables)}: {part} under parts: in pseudogate.yaml; "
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


def unserved_hint(name: str, tables: Sequence[Table], catalog_tables: Sequence[Table] = ()) -> str:
    """The sentence a missing-column answer ends with when the name is the part a token column of
    these tables could serve, which the owner has not listed under ``parts:``; empty otherwise."""
    folded = ascii_lower(name)
    for table in tables:
        for column in table.columns:
            if ascii_lower(unlisted(table, column)) == folded:
                return _turn_on(table, column, could_take(column), catalog_tables)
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


def domain_refusal(table: Table, part: Column, literal: str) -> str:
    """The refusal for testing a domain part with =, <> or IN against a domain it does not hold,
    in the same words whether no address or a few have it, so the refusal says no more than the
    count of 0 a test would give."""
    if literal != literal.lower():
        return (
            f"{part.part_name} holds each domain in lowercase, so it never holds '{literal}'. Compare it with "
            f"'{literal.lower()}'."
        )
    return (
        f"{part.part_name} does not hold '{literal}': a domain that fewer than {part.part_min_rows} different addresses "
        f"in {table.display_name} share comes back as '{OTHER}', so a test against '{literal}' cannot count its "
        f"rows. Fewer than {part.part_min_rows} different addresses there have that domain, possibly none. Compare "
        f"{part.part_name} with '{OTHER}' to count the small domains together."
    )


def served_domains(column: Column, source: exp.Table, dialect: str) -> exp.Select:
    value = sql(column, exp.column(column.name, quoted=True), dialect)
    return exp.select(exp.alias_(value, "domain_value", quoted=True)).from_(source.copy())


def unheld_domain_index(whole: exp.Query, asked: list[tuple[str, int]]) -> exp.Select:
    """Index of the first absent or small literal on this source, NULL if all are held."""
    failure = exp.Case()
    for literal, index in asked:
        equal = exp.EQ(this=exp.column("domain_value", quoted=True), expression=exp.Literal.string(literal))
        matching = exp.Count(this=exp.Case().when(equal, exp.Literal.number(1)))
        failure = failure.when(exp.EQ(this=matching, expression=exp.Literal.number(0)), exp.Literal.number(index))
    return exp.select(exp.alias_(failure, "failed", quoted=True)).from_(whole.subquery("domain_cohort"))


def type_name(part: str, dialect: str) -> str:
    """The type a part comes back as, spelled as the database spells its own types in schema."""
    if part == YEAR:
        return {"sqlite": "INTEGER", "duckdb": "INTEGER", "postgres": "integer", "mysql": "bigint", "bigquery": "INT64"}[dialect]
    return {"sqlite": "TEXT", "duckdb": "VARCHAR", "postgres": "text", "mysql": "varchar", "bigquery": "STRING"}[dialect]
