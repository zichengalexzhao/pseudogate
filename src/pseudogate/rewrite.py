"""Rewrite an agent's SQL so personal columns can only be read as tokens.

Every reference to a table with personal columns is replaced by a subquery over that
table which already returns tokens in those columns. Whatever the agent's SQL does
next (joins, filters, functions, whole-row references, error messages), it only ever
sees tokens, because the raw values are hidden below the subquery. The other checks
here keep the agent away from paths around that subquery: other statements, table
functions, functions that read data by name, and tables outside the catalog.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from . import phi as phi_rules
from .catalog import Catalog, Column, Table, ascii_lower, normalize
from .refusal import Refused
from .tokens import TOKEN_PATTERN, token_sql

DIALECT_NAMES = {"duckdb": "DuckDB", "postgres": "Postgres", "bigquery": "BigQuery"}

# Functions sqlglot does not recognise arrive as Anonymous. Those can read files,
# settings or other tables by name (query_to_xml, pg_read_file, getenv, query, ...),
# so only these known-pure ones pass unless the server owner allows more.
DEFAULT_ALLOWED_FUNCTIONS = {
    "duckdb": frozenset({
        "age", "bar", "bit_count", "damerau_levenshtein", "date_part", "entropy", "even",
        "favg", "fsum", "gcd", "hamming", "hash", "histogram", "isfinite", "jaccard", "lcm",
        "list_agg", "ord", "prefix", "product", "reservoir_quantile", "row_to_json", "suffix",
        "to_json", "yearweek",
    }),
    "postgres": frozenset({
        "age", "isfinite", "json_build_object", "jsonb_agg", "jsonb_array_length",
        "jsonb_build_object", "jsonb_extract_path_text", "jsonb_typeof", "num_nonnulls",
        "num_nulls", "octet_length", "pg_typeof", "regexp_matches", "regexp_split_to_array",
        "row_to_json", "to_json", "to_jsonb",
    }),
    "bigquery": frozenset({"iferror"}),
}

# Recognised functions that read files or change state.
DENIED_FUNCTIONS = (exp.ReadCSV, exp.ReadParquet, exp.NextValueFor)

WRITE_NODES = (
    exp.DML, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Into, exp.Lock, exp.Set,
    exp.Pragma, exp.Use, exp.Transaction, exp.Commit, exp.Rollback, exp.Describe,
    exp.Show, exp.Grant, exp.Revoke, exp.Analyze, exp.Refresh, exp.Cache, exp.Uncache,
    exp.LoadData, exp.Kill, exp.Summarize, exp.TruncateTable, exp.Attach, exp.Detach,
    exp.Install, exp.Declare, exp.Execute, exp.Comment,
)

PARAMETER_NODES = (exp.Placeholder, exp.Parameter, exp.SessionParameter)

COMPARISONS = (
    exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.Like, exp.ILike, exp.SimilarTo, exp.Glob, exp.RegexpLike, exp.RegexpILike,
    exp.StartsWith, exp.EndsWith, exp.Contains, exp.In, exp.Between,
)

# Table clauses that stay on the raw table inside the token subquery: they choose
# which rows or which version are read, never which values come out.
INNER_TABLE_ARGS = ("version", "system_time", "when", "only", "sample", "partition")
# Table clauses that move outside, onto the token subquery.
OUTER_TABLE_ARGS = ("alias", "pivots", "joins", "laterals")


# The endpoint for Postgres clients swaps these for hints that name its own commands.
UNKNOWN_TABLE_HINT = "Call list_tables to see the tables you can read."
TABLE_FUNCTION_HINT = "query the tables that list_tables shows."


@dataclass
class Rewritten:
    sql: str
    tables: list[Table]
    uses_key: bool
    # Output columns (by position) whose text may come from a column found to hold personal
    # data inside text; None when that cannot be traced, so every output column counts.
    text_columns: frozenset[int] | None = frozenset()
    columns: list[tuple[Table, Column]] = field(default_factory=list)  # catalog columns the query reads
    # The SQL as the audit log keeps it. In PHI mode it names stand-ins where ``sql`` has the
    # keyed tokens they stand for, which must never leave the process.
    log_sql: str = ""
    # Token columns stored as another type than text (a date, a number) that the query hands
    # to a function, cast, arithmetic or comparison, which would need that type.
    typed_tokens: list[Column] = field(default_factory=list)
    # PHI mode: for each output column, its name when it reads a column whose change the
    # database already made, else None. None when the select list cannot be traced. Every output
    # column but those is cleaned.
    settled_outputs: tuple[str | None, ...] | None = None
    # For each output position, the piece of cleaned text to cut from its whole cell, or None;
    # None for the whole tuple when the query reads no piece.
    text_pieces: tuple[phi_rules.Piece | None, ...] | None = None
    # The text literals the client typed outside any filter. They can come back in a result,
    # where a cleaner would give a personal value in one the token or stand-in a column has.
    typed_text: tuple[str, ...] = ()
    # Every text literal of the query, filters included. A database error can quote one.
    all_text: tuple[str, ...] = ()


def rewrite(
    sql: str,
    catalog: Catalog,
    *,
    max_rows: int,
    allow_functions: frozenset[str] = frozenset(),
    phi: phi_rules.Mode | None = None,
) -> Rewritten:
    dialect = catalog.dialect
    tree = _parse_one(sql, dialect)
    _check_nodes(tree, dialect, DEFAULT_ALLOWED_FUNCTIONS[dialect] | allow_functions)

    sources: list[tuple[exp.Table, Table]] = []
    for node in list(tree.find_all(exp.Table)):
        if _is_cte_reference(node, dialect):
            continue
        table = catalog.resolve(node)
        if table is None:
            raise Refused(
                "unknown-table",
                f"Table {node.sql(dialect=dialect)} is not available. {UNKNOWN_TABLE_HINT}",
            )
        sources.append((node, table))

    typed_text = _typed_text(tree)
    # A date-part word names no person, and leaving it out keeps an error's hint about it.
    all_text = tuple(
        dict.fromkeys(
            str(n.this)
            for n in tree.find_all(exp.Literal)
            if n.is_string and str(n.this).strip() and not _is_date_part_unit(n)
        )
    )
    swaps: list[tuple[exp.Literal, str]] = []
    typed_tokens: list[Column] = []
    settled_outputs = None
    text_pieces = None
    if phi:
        swaps, pieces = phi_rules.check_query(tree, sources, phi.fakes)
        text_pieces = phi_rules.cut_pieces(tree, pieces)
        text_columns: frozenset[int] | None = frozenset()
        settled_outputs = _settled_outputs(tree, sources)
    else:
        token_column = _token_column_finder(sources)
        _refuse_typed_filters(tree, token_column)
        # Before the trace: cutting a piece puts its whole column in the select list, which the
        # trace then marks for cleaning.
        text_pieces = phi_rules.cut_pieces(tree, phi_rules.check_text(tree, sources))
        _refuse_token_math(tree, token_column)
        text_columns = _text_output_columns(tree, sources)
        typed_tokens = _typed_token_uses(tree, token_column, dialect)
    columns = _read_columns(tree, sources)

    uses_key = False
    for node, table in sources:
        if phi and any(c.change not in (phi_rules.VALUE, phi_rules.PUBLIC) for c in table.columns):
            _unqualify_columns(tree, node)
            node.replace(_token_subquery(node, table, catalog, phi.cutoff()))
            uses_key = uses_key or any(c.change == phi_rules.FAKE for c in table.columns)
        elif table.personal and not phi:
            _unqualify_columns(tree, node)
            node.replace(_token_subquery(node, table, catalog))
            uses_key = True
        else:
            ref = catalog.table_ref(table)
            for key, value in node.args.items():
                if key not in ("this", "db", "catalog") and value is not None:
                    ref.set(key, value)
            node.replace(ref)

    _cap_rows(tree, max_rows + 1)
    unique = list({id(t): t for _, t in sources}.values())
    log_sql = tree.sql(dialect=dialect)
    for literal, token in swaps:
        literal.set("this", token)
        literal.set("is_string", True)
    return Rewritten(
        sql=tree.sql(dialect=dialect) if swaps else log_sql,
        tables=unique,
        uses_key=uses_key,
        text_columns=text_columns,
        columns=columns,
        log_sql=log_sql,
        typed_tokens=typed_tokens,
        settled_outputs=settled_outputs,
        text_pieces=text_pieces,
        typed_text=typed_text,
        all_text=all_text,
    )


# Clauses that only choose rows: a literal there is never returned.
_FILTER_CLAUSES = (exp.Where, exp.Having, exp.Qualify, exp.Limit, exp.Offset)


def _typed_text(tree: exp.Expression) -> tuple[str, ...]:
    """The distinct text literals of a query that sit outside a filter, in the order typed."""
    found: dict[str, None] = {}
    for node in tree.find_all(exp.Literal):
        if not node.is_string or not str(node.this).strip():
            continue
        if node.find_ancestor(*_FILTER_CLAUSES) is not None:
            continue
        if _in_join_condition(node):
            continue
        parent = node.parent
        if _is_date_part_unit(node):
            continue
        if isinstance(parent, exp.Cast) and not parent.to.is_type(*exp.DataType.TEXT_TYPES):
            continue  # DATE '2024-01-01' is read as a date, not returned as text
        found.setdefault(str(node.this))
    return tuple(found)


# A date part or unit word names no person. Format and parse functions are not skipped:
# strftime and to_char copy any text that is not a format code into their result.
_DATE_PART_NODES = (exp.DateTrunc, exp.TimestampTrunc, exp.Extract)
_DATE_PART_FUNCTIONS = frozenset(
    {"date_part", "datepart", "date_trunc", "datetime_trunc", "timestamp_trunc", "time_trunc", "extract"}
)
_DATE_PART_UNITS = frozenset(
    {
        "year", "quarter", "month", "week", "day", "hour", "minute", "second", "millisecond", "microsecond",
        "dow", "doy", "dayofweek", "dayofyear", "dayofmonth", "isodow", "isoyear", "epoch", "decade",
        "century", "millennium", "weekday", "yearweek", "isoweek", "julian", "timezone", "date", "time",
    }
)  # fmt: skip


def _is_date_part_unit(literal: exp.Literal) -> bool:
    """Whether a text literal is the unit word of a date function, such as 'dow' in date_part('dow', d)."""
    parent = literal.parent
    named = isinstance(parent, _DATE_PART_NODES) or (
        isinstance(parent, exp.Anonymous) and str(parent.this).lower() in _DATE_PART_FUNCTIONS
    )
    return named and str(literal.this).strip().lower() in _DATE_PART_UNITS


def _in_join_condition(node: exp.Expression) -> bool:
    child = node
    while child.parent is not None:
        if isinstance(child.parent, exp.Join) and child is child.parent.args.get("on"):
            return True
        child = child.parent
    return False


def _read_columns(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> list[tuple[Table, Column]]:
    """The catalog columns a query reads, for the audit log.

    A column counts when the query names it or a field of it, as in ``intake.name``, and every
    column of a table counts when the query reads the table whole: ``*``, ``t.*``,
    ``COLUMNS()``, a ``#2`` position, a natural join or a whole-row reference such as
    ``to_json(t)``. Names are matched without following scopes, so a name two tables share
    counts for both: the list errs toward more columns than the query reads.
    """
    named: set[tuple[str, str]] = set()  # (qualifier, or "" when unqualified; column name)
    whole: set[str] = set()  # qualifiers read whole; "" means every table
    # Each qualifier that may be a column whose field is read, as intake in intake.name or
    # p.intake.name, which sqlglot reads as a column named name: (its qualifier or ""; its name).
    fields: set[tuple[str, str]] = set()
    for node in tree.find_all(exp.Column):
        qualifier = ascii_lower(node.table) if node.table else ""
        if isinstance(node.this, exp.Star):
            whole.add(qualifier)
        else:
            named.add((qualifier, ascii_lower(node.name)))
        parts = [ascii_lower(part) for part in (node.table, node.db, node.catalog)]
        fields |= {(outer, name) for name, outer in zip(parts, parts[1:] + [""]) if name}
    for join in tree.find_all(exp.Join):
        for identifier in join.args.get("using") or []:
            named.add(("", ascii_lower(identifier.name)))
        if str(join.args.get("method") or "").upper() == "NATURAL":
            whole.add("")
    if any(not isinstance(star.parent, (exp.Count, exp.Column)) for star in tree.find_all(exp.Star)):
        whole.add("")
    # COLUMNS('e.*') and COLUMNS(lambda) pick columns by pattern, which is not traced.
    if any(True for _ in tree.find_all(exp.Columns, exp.PositionalColumn)):
        whole.add("")

    chosen: dict[int, set[str]] = {}
    for node, table in sources:
        reference = ascii_lower(node.alias_or_name)
        names = {ascii_lower(c.name) for c in table.columns}
        picked = chosen.setdefault(id(table), set())
        row_read = any(q == "" and n == reference and n not in names for q, n in named)
        if whole & {"", reference} or row_read:
            picked.update(names)
        else:
            picked.update(n for q, n in named if q in ("", reference) and n in names)
            picked.update(n for q, n in fields if (q == reference or (q == "" and n != reference)) and n in names)
    read: list[tuple[Table, Column]] = []
    for table in {id(t): t for _, t in sources}.values():
        read += [(table, c) for c in table.columns if ascii_lower(c.name) in chosen[id(table)]]
    return read


def _text_output_columns(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> frozenset[int] | None:
    """Which output columns may carry text from a column detected to hold personal data inside text.

    Traced only for one plain SELECT whose output columns line up with its select list. The
    trace is by name: a select item is marked when it mentions such a column, a table (a
    whole-row read such as ``to_json(s)``) that has one, or an earlier marked item's alias.
    Anything it cannot follow (stars, ``COLUMNS()``, ``#2`` positions, ``SELECT AS STRUCT``, subqueries, set operations, CTEs, column
    alias lists, table functions) gives None, which means every output column is cleaned.
    """
    flagged = {ascii_lower(c.name) for _, table in sources for c in table.columns if c.clean_text}
    if not flagged:
        return frozenset()
    if not isinstance(tree, exp.Select) or len(list(tree.find_all(exp.Select))) != 1:
        return None
    if any(isinstance(n, exp.Star) and not isinstance(n.parent, exp.Count) for n in tree.find_all(exp.Star)):
        return None
    if any(True for _ in tree.find_all(exp.Columns, exp.PositionalColumn, exp.Unnest, exp.Lateral, exp.Pivot, exp.Values, exp.With)):
        return None
    if tree.args.get("kind"):  # BigQuery SELECT AS STRUCT / AS VALUE: the output is one value, not the select list
        return None
    if any(alias.args.get("columns") for alias in tree.find_all(exp.TableAlias)):
        return None
    holders = {  # a table's names in this query, for whole-row reads
        ascii_lower(node.alias_or_name)
        for node, table in sources
        if any(c.clean_text for c in table.columns)
    }
    marked = flagged | holders
    found: set[int] = set()
    changed = True
    while changed:
        changed = False
        for index, item in enumerate(tree.expressions):
            if index in found:
                continue
            if any(ascii_lower(c.name) in marked for c in item.find_all(exp.Column)):
                found.add(index)
                changed = True
                if item.alias:
                    marked = marked | {ascii_lower(item.alias)}
    return frozenset(found)


def _settled_outputs(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> tuple[str | None, ...] | None:
    """For one plain SELECT, each output column's name when it is a bare reference to a column
    whose PHI change the database already made, on a table this SELECT reads directly; None for
    any other output.

    Every change but cleaning in this process is made in the database: a stand-in, a year, the
    first 3 ZIP digits, an age, a number, or a column listed as public passed as stored. The
    cleaner must leave those alone, since the finder can read a year such as 1951 as an age or a
    ZIP3 as a code and change it again. A star over catalog tables stands for their columns as
    PHI mode serves them, in FROM order. The check follows the reference, not the output name, so
    ``notes AS state`` is still cleaned. An unqualified name counts only when every relation in
    the FROM is a catalog table and each that has the name changes it in the database. Anything
    else, such as a CTE, a subquery, a set operation, or a star with EXCLUDE or over a USING or
    NATURAL join, gives None for the whole query, and then every output is cleaned.
    """
    if not isinstance(tree, exp.Select) or tree.args.get("kind"):
        return None
    catalog_tables = {id(node): table for node, table in sources}
    relations: dict[str, Table | None] = {}
    from_ = tree.args.get("from_")
    joins = tree.args.get("joins") or []
    for relation in [from_.this if from_ else None, *(join.this for join in joins)]:
        if relation is None:
            continue
        table = catalog_tables.get(id(relation)) if isinstance(relation, exp.Table) else None
        relations[ascii_lower(relation.alias_or_name)] = table
    if tree.args.get("laterals"):
        return None
    aliases = {ascii_lower(item.alias) for item in tree.expressions if isinstance(item, exp.Alias)}
    outputs: list[str | None] = []
    for item in tree.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(inner, exp.Star):
            # A USING or NATURAL join merges columns of the same name, so the star's columns
            # no longer line up with the tables'.
            if any(inner.args.values()) or any(j.args.get("using") or j.args.get("method") for j in joins):
                return None
            tables = list(relations.values())
        elif isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star):
            if any(inner.this.args.values()) or inner.args.get("db") is not None:
                return None
            tables = [relations.get(ascii_lower(inner.table))]
        else:
            outputs.append(item.alias_or_name if _reads_settled(inner, relations, aliases) else None)
            continue
        if not tables or any(table is None for table in tables):
            return None
        for table in tables:
            outputs.extend(_served_outputs(table))
    return tuple(outputs)


def _served_outputs(table: Table) -> list[str | None]:
    """A star's outputs for one table, as _token_subquery serves it: removed and withheld columns
    are left out, and a table with none left answers one placeholder column."""
    served = [c for c in table.columns if c.change not in phi_rules.HIDDEN]
    if not served:
        return [None]
    return [None if c.change == phi_rules.CLEAN else c.name for c in served]


def _reads_settled(item: exp.Expression, relations: dict[str, Table | None], aliases: set[str]) -> bool:
    if not isinstance(item, exp.Column) or item.args.get("db") is not None:
        return False
    name = ascii_lower(item.name)

    def settled_in(table: Table) -> bool | None:
        # Names that differ only in case are two columns on a case-sensitive database; both must be settled.
        changes = [c.change for c in table.columns if ascii_lower(c.name) == name]
        return all(change != phi_rules.CLEAN for change in changes) if changes else None

    if item.table:
        table = relations.get(ascii_lower(item.table))
        return table is not None and settled_in(table) is True
    if name in aliases or not relations or any(table is None for table in relations.values()):
        return False
    found = [settled for table in relations.values() if (settled := settled_in(table)) is not None]
    return bool(found) and all(found)


def _parse_one(sql: str, dialect: str) -> exp.Expression:
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except ParseError as error:
        detail = error.errors[0] if error.errors else {}
        where = f" (line {detail.get('line')}, column {detail.get('col')})" if detail else ""
        description = detail.get("description", "syntax error")
        raise Refused(
            "parse", f"The query is not valid {DIALECT_NAMES[dialect]} SQL: {description}{where}."
        ) from None
    if len(statements) != 1:
        raise Refused("statements", "Send exactly one SELECT statement at a time.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise Refused("read-only", "pseudogate is read-only: only SELECT queries run.")
    return tree


def _check_nodes(tree: exp.Expression, dialect: str, allowed: frozenset[str]) -> None:
    for node in tree.walk():
        if isinstance(node, WRITE_NODES):
            raise Refused(
                "read-only",
                "pseudogate is read-only: only SELECT queries run. "
                "Writes, SELECT INTO, row locks and commands are refused.",
            )
        if isinstance(node, PARAMETER_NODES):
            raise Refused(
                "parameter", "Query parameters are not accepted; write values into the SQL instead."
            )
        if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)):
            name = node.name
            if isinstance(node.parent, exp.Dot) or ascii_lower(name) not in allowed:
                raise Refused(
                    "function",
                    f"Function {name}() is not available through pseudogate. Use standard SQL "
                    "functions, or ask the server owner to add it to allow_functions.",
                )
        elif isinstance(node, DENIED_FUNCTIONS):
            raise Refused(
                "function", f"{node.sql(dialect=dialect)} reads outside the database tables and is refused."
            )
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise Refused(
                "table-function",
                f"Table functions are not available through pseudogate; {TABLE_FUNCTION_HINT}",
            )


def _cte_name(cte: exp.CTE, dialect: str) -> str | None:
    alias = cte.args.get("alias")
    ident = alias.this if isinstance(alias, exp.TableAlias) else None
    return normalize(ident, dialect) if isinstance(ident, exp.Identifier) else None


def _is_cte_reference(table: exp.Table, dialect: str) -> bool:
    """True when the database will read this name from a WITH clause in scope.

    When unsure this answers False: the name is then treated as a real table, which
    is refused or tokenized, never read raw.
    """
    if table.args.get("db") is not None or table.args.get("catalog") is not None:
        return False
    if not isinstance(table.this, exp.Identifier):
        return False
    name = normalize(table.this, dialect)
    child, node = table, table.parent
    while node is not None:
        if isinstance(node, exp.With):
            ctes = node.expressions
            index = next((i for i, cte in enumerate(ctes) if cte is child), None)
            if index is not None:
                # A CTE sees the CTEs before it. A recursive one also sees itself, but
                # only in its recursive term: the right arm of a two-branch UNION. In the
                # anchor arm, and in any other set operation, DuckDB reads the real
                # table of that name, so there the name must be treated as that table.
                visible = list(ctes[:index])
                if node.args.get("recursive") and _in_recursive_term(table, ctes[index].this):
                    visible.append(ctes[index])
                if any(_cte_name(cte, dialect) == name for cte in visible):
                    return True
        else:
            with_ = node.args.get("with_")
            if isinstance(with_, exp.With) and child is not with_:
                if any(_cte_name(cte, dialect) == name for cte in with_.expressions):
                    return True
        child, node = node, node.parent
    return False


def _in_recursive_term(table: exp.Table, body: exp.Expression) -> bool:
    if not isinstance(body, exp.Union) or isinstance(body.this, exp.SetOperation):
        return False
    if any(body.args.get(key) for key in ("by_name", "side", "kind", "on")):
        return False
    node = table
    while node is not None and node is not body:
        if node is body.expression:
            return True
        node = node.parent
    return False


def _unqualify_columns(tree: exp.Expression, node: exp.Table) -> None:
    """Drop the schema from columns that name it with an unaliased table: main.customers.id.

    The table becomes a subquery named after the table alone, which a column naming the
    schema too no longer finds. BI tools such as Metabase write every column this way.
    """
    if node.args.get("alias") is not None or not node.db:
        return
    names = [ascii_lower(node.catalog), ascii_lower(node.db), ascii_lower(node.name)]
    for column in tree.find_all(exp.Column):
        if not column.args.get("db"):
            continue
        written = [ascii_lower(column.catalog), ascii_lower(column.db), ascii_lower(column.table)]
        if written[1:] == names[1:] and written[0] in ("", names[0]):
            column.set("db", None)
            column.set("catalog", None)


def _token_subquery(node: exp.Table, table: Table, catalog: Catalog, birth_cutoff: int | None = None) -> exp.Subquery:
    """The subquery that stands in for a table: tokens for personal columns, or with
    ``birth_cutoff`` set, every column's PHI mode change (phi.py)."""
    dialect = catalog.dialect
    unsupported = [
        key for key, value in node.args.items()
        if value not in (None, False, [])
        and key not in ("this", "db", "catalog", *INNER_TABLE_ARGS, *OUTER_TABLE_ARGS)
    ]
    if unsupported:
        raise Refused(
            "table-clause",
            f"That table clause is not supported on {table.display_name}, "
            + ("which PHI mode changes." if birth_cutoff is not None else "which has personal columns."),
        )
    inner = catalog.table_ref(table)
    for key in INNER_TABLE_ARGS:
        if node.args.get(key) is not None:
            inner.set(key, node.args[key])
    projection = []
    for column in table.columns:
        ref = exp.column(column.name, quoted=True)
        if birth_cutoff is not None and column.change != phi_rules.FAKE:
            changed = phi_rules.column_sql(column, ref, birth_cutoff)
            if changed is not None:
                projection.append(changed if changed is ref else exp.alias_(changed, column.name, quoted=True))
        elif column.kind:
            projection.append(
                exp.alias_(token_sql(ref, column.kind, dialect, column.type), column.name, quoted=True)
            )
        else:
            projection.append(ref)
    if not projection:
        # Every column is removed or withheld: the table still answers COUNT(*).
        projection.append(exp.alias_(exp.Literal.number(1), "pseudogate_no_columns", quoted=True))
    subquery = exp.Subquery(this=exp.select(*projection).from_(inner))
    alias = node.args.get("alias") or exp.TableAlias(this=node.this.copy())
    subquery.set("alias", alias)
    for key in ("pivots", "joins", "laterals"):
        if node.args.get(key):
            subquery.set(key, node.args[key])
    return subquery


def _token_column_finder(sources: list[tuple[exp.Table, Table]]):
    """A function that gives the token column a column reference in the SQL names, or None.

    A qualified name is looked up in the table its qualifier names; any other name, such as
    one qualified by a CTE or subquery alias, matches a token column of that name in any
    table the query reads.
    """
    by_reference: dict[str, Table] = {}
    by_name: dict[str, Column] = {}
    for node, table in sources:
        alias = node.args.get("alias")
        ref_ident = alias.this if isinstance(alias, exp.TableAlias) and alias.this else node.this
        by_reference[ascii_lower(ref_ident.this)] = table
        for column in table.columns:
            if column.kind:
                by_name.setdefault(ascii_lower(column.name), column)

    def find(column: exp.Column) -> Column | None:
        name = ascii_lower(column.name)
        table = by_reference.get(ascii_lower(column.table)) if column.table else None
        if table is None:
            return by_name.get(name)
        return next((c for c in table.columns if c.kind and ascii_lower(c.name) == name), None)

    return find


def _refuse_typed_filters(tree: exp.Expression, token_column) -> None:
    """Refuse comparisons of a personal column with a typed value.

    The comparison could never match, because the column is a token by then. Refusing
    it tells the agent why and how to filter instead.
    """
    for node in tree.walk():
        if not isinstance(node, COMPARISONS):
            continue
        sides = [node.this]
        if isinstance(node, exp.Between):
            sides += [node.args.get("low"), node.args.get("high")]
        elif isinstance(node, exp.In):
            sides += list(node.expressions)
        else:
            sides.append(node.args.get("expression"))
        sides = [s for s in sides if isinstance(s, exp.Expression)]
        for i, side in enumerate(sides):
            found = _compared_token(side, token_column)
            if not found:
                continue
            if any(_is_typed_value(other) for j, other in enumerate(sides) if j != i):
                name, kind = found.name, found.kind
                raise Refused(
                    "typed-filter",
                    f"{name} comes back as a token ({kind}_...), so it cannot be compared with a "
                    f"typed value. Compare it with a token from an earlier result "
                    f"({name} = '{kind}_0123456789abcdef'), join on {name}, or count it with "
                    f"COUNT(DISTINCT {name}).",
                )


# Parts of a window or subquery that only choose which rows it reads, how they are grouped
# and in what order. The value it returns never comes from them.
_ROW_CHOOSING = (
    (exp.Window, frozenset({"partition_by", "order", "spec"})),
    (
        (exp.Select, exp.SetOperation),
        frozenset({"where", "group", "having", "qualify", "windows", "order", "limit", "offset"}),
    ),
    (exp.Join, frozenset({"on", "using", "match_condition"})),
)


def _compared_token(side: exp.Expression, token_column) -> Column | None:
    """The token column whose value can reach this side of a comparison, if any.

    A token in a window's PARTITION BY or ORDER BY, or in a subquery's WHERE, JOIN ... ON,
    GROUP BY, HAVING, QUALIFY, ORDER BY or LIMIT, does not count: row_number() OVER
    (PARTITION BY email) is a number, and a subquery returns its select list. A window
    function's arguments and a subquery's select list and FROM still count, so
    lag(email) OVER (...) and (SELECT email FROM ...) do.

    A COUNT, a condition (IS NULL, a comparison, AND, NOT), a CASE or IF test and an
    aggregate's FILTER clause return a number or a boolean, never the token, so they
    do not count either.
    """
    queue = deque([side])
    while queue:
        node = queue.popleft()
        if isinstance(node, exp.Column):
            found = token_column(node)
            if found:
                return found
            continue
        if isinstance(node, (exp.Predicate, exp.Connector, exp.Not, exp.Count)):
            continue
        skipped = next((keys for kinds, keys in _ROW_CHOOSING if isinstance(node, kinds)), frozenset())
        if isinstance(node, (exp.Case, exp.If)):
            skipped = skipped | {"this"}
        elif isinstance(node, exp.Filter):
            skipped = skipped | {"expression"}
        queue.extend(child for child in node.iter_expressions() if child.arg_key not in skipped)
    return None


# Functions that take a token as readily as the value it stands for, so a token column
# inside one is never the cause of a type error the database reports. MIN and MAX are
# not here: they are refused, because their answer would be about the token.
TOKEN_SAFE = (exp.Count, exp.AnyValue, exp.Coalesce, exp.ArrayAgg, exp.GroupConcat)
# Functions, casts, arithmetic (including unary minus) and comparisons. AND, OR and || are
# left out: they never need a date or number.
TYPED_USES = (exp.Func, exp.Binary, exp.Between, exp.In, exp.Neg)


# A sort or a string measure of a token answers about the token, not the value: a token
# sort, or the letters of the token. Refusing is the point; a wrong answer is worse.
_TOKEN_MATH = {
    exp.Min: "MIN",
    exp.Max: "MAX",
    exp.Substring: "substr",
    exp.Length: "length",
    exp.Left: "left",
    exp.Right: "right",
    exp.ByteLength: "byte_length",
    exp.BitLength: "bit_length",
}
# octet_length parses as an unknown function on DuckDB and Postgres, so it goes by name.
_TOKEN_MATH_NAMES = {"octet_length": "octet_length"}
_STILL_WORKS = "Group by it, count it, or filter on a token already seen."


def _refuse_token_math(tree: exp.Expression, token_column) -> None:
    """Refuse ORDER BY, MIN, MAX, substr and length on a token column.

    The answer would be about the token, not the value. PHI mode already refuses
    the same shapes.
    """
    for node in tree.find_all(*_TOKEN_MATH, exp.Anonymous):
        if isinstance(node, exp.Anonymous):
            operation = _TOKEN_MATH_NAMES.get(ascii_lower(str(node.name)))
            argument = node.expressions[0] if node.expressions else None
        else:
            operation = _TOKEN_MATH[type(node)]
            argument = node.this
        if operation is None:
            continue
        found = _token_inside(argument, token_column)
        if found:
            raise Refused("token-math", _token_math_message(found.name, operation))
    for order in tree.find_all(exp.Order):
        parent = order.parent
        if isinstance(parent, exp.Window):
            for ordered in order.expressions:
                found = _bare_token(ordered.this, token_column)
                if found:
                    raise Refused("token-math", _token_math_message(found.name, "ORDER BY"))
            continue
        lists = _output_lists(parent)
        aliases: dict[str, exp.Expression] = {}
        for items in lists:
            for item in items:
                if isinstance(item, exp.Alias):
                    aliases.setdefault(ascii_lower(item.alias), item.this)
        for ordered in order.expressions:
            found = _ordered_token(ordered.this, token_column, lists, aliases)
            if found:
                raise Refused("token-math", _token_math_message(found.name, "ORDER BY"))


def _token_math_message(name: str, operation: str) -> str:
    return f"{name} is a token, so {operation} is not run on it. {_STILL_WORKS}"


def _token_inside(node: exp.Expression | None, token_column) -> Column | None:
    """The token column whose value reaches the function, if any.

    A column that only feeds a condition (a comparison, IS NULL, a CASE test)
    never returns its value, so a filter on a token already seen still works there.
    Subqueries are not followed: a scalar subquery that returns a token is not refused.
    """
    if node is None:
        return None
    if isinstance(node, exp.Column):
        return token_column(node)
    if isinstance(node, (exp.Predicate, exp.Connector, exp.Not, exp.Subquery)):
        return None
    for key, child in node.args.items():
        if isinstance(node, exp.Case) and key == "this":
            continue
        if isinstance(node, exp.If) and key == "this":
            continue
        for item in child if isinstance(child, list) else [child]:
            if isinstance(item, exp.Expression):
                found = _token_inside(item, token_column)
                if found:
                    return found
    return None


def _bare_token(node: exp.Expression | None, token_column) -> Column | None:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Column):
        return token_column(node)
    return None


def _ordered_token(key, token_column, lists, aliases) -> Column | None:
    found = _bare_token(key, token_column)
    if found:
        return found
    while isinstance(key, exp.Paren):
        key = key.this
    if isinstance(key, exp.Column) and not key.table:
        target = aliases.get(ascii_lower(key.name))
        if target is not None:
            return _bare_token(target, token_column)
    if isinstance(key, exp.Literal) and not key.is_string and str(key.this).isdigit():
        position = int(key.this) - 1
        for items in lists:
            if 0 <= position < len(items):
                item = items[position]
                target = item.this if isinstance(item, exp.Alias) else item
                found = _bare_token(target, token_column)
                if found:
                    return found
    if isinstance(key, exp.Var) and key.name.upper() == "ALL":
        for items in lists:
            for item in items:
                target = item.this if isinstance(item, exp.Alias) else item
                found = _bare_token(target, token_column)
                if found:
                    return found
    return None


def _output_lists(query: exp.Expression | None) -> list[list[exp.Expression]]:
    if isinstance(query, exp.Subquery):
        return _output_lists(query.this)
    if isinstance(query, exp.Select):
        return [list(query.expressions or [])]
    if isinstance(query, exp.SetOperation):
        return _output_lists(query.this) + _output_lists(query.expression)
    return []


def _typed_token_uses(tree: exp.Expression, token_column, dialect: str) -> list[Column]:
    """Token columns stored as another type than text that the SQL hands to a function,
    cast, arithmetic or comparison.

    A token is text, so the database cannot apply year(), + INTERVAL, a cast to DATE or a
    comparison with a date to it. When the database rejects such a query for a type error,
    the gateway names these columns instead of passing on an error that quotes the rewrite.
    """
    found: dict[int, Column] = {}
    for node in tree.find_all(exp.Column):
        column = token_column(node)
        if column is None or not _stored_as_non_text(column.type, dialect):
            continue
        parent = node.parent
        while isinstance(parent, (exp.Paren, exp.Distinct)):
            parent = parent.parent
        if isinstance(parent, TOKEN_SAFE):
            continue
        if isinstance(parent, exp.Cast) and parent.to.is_type(*exp.DataType.TEXT_TYPES):
            continue
        if isinstance(parent, TYPED_USES) and not isinstance(parent, (exp.Connector, exp.DPipe)):
            found.setdefault(id(column), column)
    return list(found.values())


def _stored_as_non_text(stored_type: str, dialect: str) -> bool:
    """True when the column's stored type is known and is not text.

    An unknown type, such as Postgres's USER-DEFINED for an enum or citext, counts as text:
    the gateway then claims nothing about it.
    """
    try:
        built = exp.DataType.build(stored_type, dialect=dialect)
    except (ParseError, ValueError):
        return False
    unknown = (exp.DataType.Type.USERDEFINED, exp.DataType.Type.UNKNOWN)
    return not built.is_type(*exp.DataType.TEXT_TYPES, *unknown)


def _is_typed_value(side: exp.Expression) -> bool:
    if side.find(exp.Column) is not None or side.find(exp.Query) is not None:
        return False
    for literal in side.find_all(exp.Literal):
        if not (literal.is_string and TOKEN_PATTERN.match(literal.this)):
            return True
    return side.find(exp.Boolean) is not None


def _cap_rows(tree: exp.Expression, cap: int) -> None:
    current = tree.args.get("limit")
    count = None
    if isinstance(current, exp.Limit):
        count = current.expression
        if current.args.get("limit_options") is not None:  # LIMIT n PERCENT and similar
            count = None
    elif isinstance(current, exp.Fetch):
        count = current.args.get("count")
    if isinstance(count, exp.Literal) and not count.is_string and count.this.isdigit():
        if int(count.this) <= cap:
            return
    tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
