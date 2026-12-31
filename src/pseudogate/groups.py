"""Tables that answer only in groups of enough people.

A marked table names its person column, whose distinct values count the people a group holds
(orders: customer_id), and a minimum. A query that reads a marked table runs only when its
outermost SELECT groups that table's rows, read in its own FROM or JOIN, with GROUP BY or with
aggregates and no GROUP BY, and reads each column outside an aggregate only through what GROUP BY
names. For each reference to a marked table, the database counts each group's distinct people.
It also checks that nonaggregate output values are uniform in each group. The gateway refuses a
failed check, or drops each row whose people count is too low. It strips the internal counts
before any cleaning or stand-in swap, and says how many groups it left out. Dropping rows from
the result rather than in HAVING preserves that number. A row read is refused because it would
return the person a hidden group holds.

Not stopped here: two answers that each hold enough people can be subtracted to find the group
they differ by, and an aggregate can pick one person's rows inside a large group, as
sum(CASE WHEN id = 29 THEN total END) does.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

from sqlglot import exp

from . import phi as phi_rules
from .catalog import Column, Table, ascii_lower
from .refusal import Refused

# The minimum when the owner names none. Google Ads Data Hub returns a result row only when it
# holds at least 50 users, the threshold it pairs with checks for differences between results.
MIN_PEOPLE = 50

REASON = "groups-only"
NONUNIFORM_OUTPUT = -1  # A database people count cannot be negative.
WAY_FORWARD = "Send GROUP BY with count, sum or avg instead."

# Each returns a number computed over the whole group. Every other aggregate is refused: min,
# max, any_value, arg_max, first, list, array_agg, string_agg, mode, median and the percentiles
# return one row's value, which a group of enough people does not hide.
ALLOWED_AGGREGATES = (
    exp.Count, exp.CountIf, exp.Sum, exp.Avg, exp.Stddev, exp.StddevPop, exp.StddevSamp, exp.Variance, exp.VariancePop,
)  # fmt: skip
# The same aggregates under DuckDB names sqlglot does not know, which arrive as Anonymous.
SAME_AGGREGATES = frozenset({"count_star", "mean", "favg", "fsum", "kahan_sum", "sumkahan"})
# The aggregates and aggregate macros in rewrite.DEFAULT_ALLOWED_FUNCTIONS, which also arrive as
# Anonymous: arbitrary is any_value, histogram and the JSON and list aggregates return every value.
OTHER_AGGREGATES = frozenset({
    "arbitrary", "entropy", "geomean", "geometric_mean", "histogram", "json_arrayagg", "json_group_array",
    "json_group_object", "jsonb_agg", "list_agg", "mad", "product", "reservoir_quantile", "sem", "weighted_avg",
})  # fmt: skip


@dataclass(frozen=True)
class Rule:
    """How a marked table is counted."""

    person: str  # the column whose distinct values are the people; a row where it is NULL counts as no one
    minimum: int = MIN_PEOPLE


@dataclass(frozen=True)
class Count:
    """A people count the rewrite added as an output column."""

    table: str  # the marked table's display name
    minimum: int
    name: str  # the output column's name, lower case
    # Counted from the end of the output columns, -1 being the last: a star's width is known only
    # to the database.
    position: int


@dataclass(frozen=True)
class Marked:
    """A reference to a marked table in the query."""

    node: exp.Table
    table: Table
    rule: Rule
    person: Column
    qualifier: exp.Identifier  # the name the query reads the table by, its alias or else its own name


def check(
    tree: exp.Expression,
    sources: list[tuple[exp.Table, Table]],
    rules: Mapping[str, Rule],
    *,
    phi: bool,
    functions: frozenset[str],
    named: Callable[[exp.Expression], str],
    dialect: str,
) -> list[Marked]:
    """The query's references to marked tables, keyed by display name in ``rules``; refused unless
    the query groups them as the module says.

    ``functions`` are the dialect's default allowed functions, of which only the scalar ones run
    on a marked table: an owner-added function could be an aggregate that returns one row's value.
    ``named`` gives how a refusal names a function, as the query wrote it.
    """
    marked = []
    for node, table in sources:
        rule = rules.get(table.display_name)
        if rule is not None:
            alias = node.args.get("alias")
            qualifier = alias.this if isinstance(alias, exp.TableAlias) and alias.this else node.this
            marked.append(Marked(node, table, rule, _person(table, rule, phi), qualifier.copy()))
    if not marked:
        return []

    def refuse(problem: str) -> Refused:
        return Refused(REASON, f"{problem} {_answers(marked)} {WAY_FORWARD}")

    if not isinstance(tree, exp.Select):
        raise refuse("UNION, INTERSECT and EXCEPT are not run on a table that answers only in groups.")
    for reference in marked:
        if not _in_own_from(reference.node, tree):
            raise refuse(
                f"{reference.table.display_name} is read inside a CTE, a subquery, a parenthesized join or LATERAL, and a "
                "table that answers only in groups is read only in the FROM or JOIN of the outermost SELECT."
            )
        if reference.node.args.get("pivots"):
            raise refuse("PIVOT and UNPIVOT are not run on a table that answers only in groups.")
        alias = reference.node.args.get("alias")
        if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
            # The people count reads the person column by its name, which the list can give another column.
            raise refuse(
                f"Column alias lists such as {alias.sql(dialect=dialect)} are not run on a table that answers only "
                "in groups; name each column with AS."
            )
    if tree.args.get("kind"):
        raise refuse(f"SELECT AS {tree.args['kind']} is not run on a table that answers only in groups.")
    if tree.find(exp.Window):
        raise refuse("Window functions (OVER) are not run on a table that answers only in groups.")
    if tree.args.get("qualify"):
        # The internal guard window must not make a client's window filter valid.
        raise refuse("QUALIFY is not run on a table that answers only in groups. Filter the groups with HAVING instead.")
    if tree.find(exp.Rollup, exp.Cube, exp.GroupingSets):
        raise refuse("ROLLUP, CUBE and GROUPING SETS are not run on a table that answers only in groups.")
    if tree.args.get("distinct"):
        raise refuse("SELECT DISTINCT is not run on a table that answers only in groups; GROUP BY gives one row per group.")
    # Every scope, not only the outermost SELECT's: on Postgres an aggregate in a subquery over
    # the outer query's columns, as in (SELECT max(o.total)), is computed in the outer query.
    for node in tree.find_all(exp.AggFunc, exp.Anonymous, exp.AnonymousAggFunc):
        if isinstance(node, ALLOWED_AGGREGATES):
            continue
        name = ascii_lower(str(node.name)) if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)) else None
        # sqlglot reads ALL or SOME over an array, as in city <> ALL (ARRAY['x']), as a call, and
        # rewrite's node check has refused every other use of those names.
        if name in ("all", "some") or name in SAME_AGGREGATES or (name in functions and name not in OTHER_AGGREGATES):
            continue
        if name is not None and name not in functions:
            raise refuse(
                f"{named(node)}() is not run on a table that answers only in groups: pseudogate cannot tell whether "
                "it returns one row's value."
            )
        raise refuse(
            f"{named(node)}() is not run on a table that answers only in groups. Of the aggregates only count, "
            "count(DISTINCT ...), sum, avg, stddev and variance run there: one such as min, max or string_agg "
            "returns one row's value."
        )
    if tree.args.get("group") is None and not _aggregates([*tree.expressions, tree.args.get("having")]):
        raise refuse("The outermost SELECT reads rows without grouping them.")
    if tree.find(exp.Columns, exp.PositionalColumn):
        raise refuse("Name the columns explicitly instead of using COLUMNS or positional column references.")
    selects = list(tree.find_all(exp.Select))
    names = [relation.alias_or_name for select in selects for relation in _from_relations(select)]
    names += [lateral.alias_or_name for select in selects for lateral in select.args.get("laterals") or []]
    for index, name in enumerate(names):
        twin = next((other for other in names[:index] if other != name and _fold(other) == _fold(name)), None)
        if twin is not None:
            # _same takes table names in any case for one name, as DuckDB does; MySQL and MariaDB on
            # Unix keep c and C apart, so GROUP BY C.city would pass for c.city. A subquery's own
            # names count too, since its columns can name the outer tables.
            raise refuse(
                f"The query names two tables or subqueries {twin} and {name}, which differ only in case. MySQL and "
                "MariaDB can read them as two tables where pseudogate reads one, so a column could return one row's "
                "value. Give each table or subquery a name that differs in more than case."
            )
    # MariaDB answers such a column with one row's value: its default sql_mode allows it, and its
    # ONLY_FULL_GROUP_BY misses a column read through a derived table, as the rewrite reads each table.
    ungrouped = _ungrouped(tree, sources)
    if ungrouped is not None:
        node, inside = ungrouped
        if isinstance(node, exp.Query):
            raise refuse(
                "GROUP BY groups by a subquery, written there or through an ordinal, an output name or GROUP BY ALL, "
                "which is not run on a table that answers only in groups: a name inside a subquery can read another "
                "table than the same name outside it, so a column could return one row's value. Group by columns, "
                "and join the table the subquery reads."
            )
        if inside:
            raise refuse(
                f"{node.sql(dialect=dialect)} is read inside a subquery of the select list, HAVING or ORDER BY, "
                "where it could be one row's value."
            )
        raise refuse(
            f"{node.sql(dialect=dialect)} is read outside an aggregate and is not in GROUP BY, so it could "
            "return one row's value."
        )
    if any(_is_star(item.unalias()) for item in tree.expressions):
        raise refuse("Select the grouped columns by name so their values can be checked.")
    for item in tree.expressions:
        for value in _unaggregated_values(item.unalias()):
            changing = next((node for node in value.walk() if _volatile(node)), None)
            if changing is not None:
                raise refuse(f"{named(changing)}() can change within a group. Use a stable expression in the output.")
    two_way = _read_two_ways(tree, sources)
    if two_way is not None:
        node, place = two_way
        if place is not None:
            raise refuse(
                f"{node.sql(dialect=dialect)} in {place} could be a column of more than one table or subquery in "
                "the FROM, which databases read differently, so a column could return one row's value. Qualify the "
                "column with its table wherever the query names it."
            )
        raise refuse(
            f"{node.sql(dialect=dialect)} in GROUP BY names both a column and the output of another expression, "
            "which databases read differently, so a column could return one row's value. Qualify the column with "
            "its table or give the output another name."
        )
    return marked


def people_counts(marked: list[Marked]) -> tuple[Count, ...]:
    return tuple(
        Count(ref.table.display_name, ref.rule.minimum, f"pseudogate_people_{index + 1}", index - len(marked))
        for index, ref in enumerate(marked)
    )


def _aggregate_value(node: exp.Expression) -> bool:
    return isinstance(node, (exp.AggFunc, exp.Filter)) or (
        isinstance(node, exp.Anonymous) and ascii_lower(node.name) in SAME_AGGREGATES
    )


def _unaggregated_values(node: exp.Expression) -> Iterator[exp.Expression]:
    if _aggregate_value(node):
        return
    if _aggregates([node]):
        for child in node.iter_expressions():
            yield from _unaggregated_values(child)
    elif node.find(exp.Column) is not None or any(_volatile(part) for part in node.walk()):
        yield node


def _volatile(node: exp.Expression) -> bool:
    return isinstance(node, (exp.Rand, exp.Randn, exp.Uuid)) or (
        isinstance(node, exp.Anonymous)
        and ascii_lower(node.name) in {"clock_timestamp", "sysdate", "timeofday", "uuid_short", "uuidv4", "uuidv7"}
    )


def _nonuniform(value: exp.Expression, dialect: str) -> exp.Expression:
    # A group can compare strings equal by collation even when their bytes differ. A tagged
    # encoding also counts SQL NULL as one of the values, separately from a non-NULL JSON null.
    if dialect == "mysql":
        payload = exp.Cast(this=value.copy(), to=exp.DataType.build("BINARY", dialect=dialect))
    else:
        function = "TO_JSON_STRING" if dialect == "bigquery" else "TO_JSON"
        payload = exp.Anonymous(this=function, expressions=[value.copy()])
        if dialect != "bigquery":
            payload = exp.Cast(this=payload, to=exp.DataType.build("TEXT", dialect=dialect))
    tagged = exp.Case(
        ifs=[exp.If(this=_null_test(value, dialect), true=exp.Literal.string("0"))],
        default=exp.Anonymous(this="CONCAT", expressions=[exp.Literal.string("1"), payload]),
    )
    if dialect == "postgres":
        binary = exp.Anonymous(this="CONVERT_TO", expressions=[tagged, exp.Literal.string("UTF8")])
    elif dialect == "duckdb":
        binary = exp.Anonymous(this="ENCODE", expressions=[tagged])
    else:
        binary = exp.Cast(this=tagged, to=exp.DataType.build("BINARY", dialect=dialect))
    return exp.GT(this=exp.Count(this=exp.Distinct(expressions=[binary])), expression=exp.Literal.number(1))


def _null_test(value: exp.Expression, dialect: str) -> exp.Expression:
    # PostgreSQL also says a non-NULL composite is IS NULL when all of its fields are NULL.
    comparison = exp.NullSafeEQ if dialect == "postgres" else exp.Is
    return comparison(this=value.copy(), expression=exp.Null())


def left_out(groups: int, counts: tuple[Count, ...]) -> str:
    """The sentence a reply adds when ``groups`` rows were dropped for holding too few people."""
    minimums = {count.table: count.minimum for count in counts}
    was = "group was" if groups == 1 else "groups were"
    if len(set(minimums.values())) == 1:
        minimum = counts[0].minimum
        tables = list(minimums)
        answer = "answers" if len(tables) == 1 else "answer"
        held = f"{groups} group held fewer than {minimum} people and was" if groups == 1 else (
            f"{groups} groups held fewer than {minimum} people each and were"
        )
        return f"{held} left out: {_listed(tables)} {answer} only in groups of at least {minimum} people."
    rules = "; ".join(f"{table} answers only in groups of at least {minimum} people" for table, minimum in minimums.items())
    return f"{groups} {was} left out for holding fewer people than a table's minimum: {rules}."


def _person(table: Table, rule: Rule, phi: bool) -> Column:
    found = [c for c in table.columns if c.name == rule.person] or [
        c for c in table.columns if ascii_lower(c.name) == ascii_lower(rule.person)
    ]
    # A person column the query cannot read would fail in the database, or count something else.
    if len(found) != 1 or found[0].hidden or (phi and found[0].change in phi_rules.HIDDEN):
        raise Refused(
            REASON,
            f"{table.display_name} answers only in groups of people counted by {rule.person}, a column pseudogate "
            "does not serve, so no query on it runs. Ask the person running pseudogate to name a column it serves.",
        )
    return found[0]


def _answers(marked: list[Marked]) -> str:
    rules = {reference.table.display_name: reference for reference in marked}
    return " ".join(
        f"{name} answers only in groups of at least {reference.rule.minimum} people, counted by {reference.person.name}."
        for name, reference in rules.items()
    )


def _in_own_from(node: exp.Table, select: exp.Select) -> bool:
    return isinstance(node.parent, (exp.From, exp.Join)) and node.parent.parent is select


def _aggregates(pending: list[exp.Expression | None]) -> bool:
    """Whether any of the expressions holds an aggregate outside its subqueries."""
    while pending:
        node = pending.pop()
        if node is None or isinstance(node, exp.Query):
            continue
        if isinstance(node, ALLOWED_AGGREGATES) or (
            isinstance(node, exp.Anonymous) and ascii_lower(str(node.name)) in SAME_AGGREGATES
        ):
            return True
        pending.extend(node.iter_expressions())
    return False


def _ungrouped(
    select: exp.Select, sources: list[tuple[exp.Table, Table]]
) -> tuple[exp.Expression, bool] | None:
    """The first subquery GROUP BY groups by, written there or reached through an ordinal, an output
    name or GROUP BY ALL; else the first column or star the select list, HAVING or ORDER BY reads
    outside every expression GROUP BY names and outside every aggregate of this SELECT, with whether
    it stands inside a subquery; None when there is none."""
    items = [item.this if isinstance(item, exp.Alias) else item for item in select.expressions]
    aliases = frozenset(ascii_lower(item.alias) for item in select.expressions if isinstance(item, exp.Alias))
    # In GROUP BY, HAVING and a sort expression a name counts as an output name only when no
    # relation in the FROM can hold a column of that name. DuckDB, Postgres and MariaDB read a
    # GROUP BY name so, but MySQL reads it as the output name when that output is a column read
    # through a subquery, as the rewrite reads every table, so check refuses a GROUP BY name both
    # readings could give (_read_two_ways). In HAVING MySQL and MariaDB read the output name, an
    # expression this check covers too, and all four databases read a name inside a sort
    # expression from the FROM first. A sort key that is a bare name is looked up in the select
    # list first.
    held = held_names(select, sources)
    # MySQL and MariaDB match names in any case beyond ASCII, as CATÉGORIE and catégorie, and
    # match the Kelvin sign to k, which ascii_lower keeps apart: such a name is never an output name.
    named = frozenset(alias for alias in aliases if held is not None and alias.isascii() and alias not in held)
    group = select.args.get("group")
    grouped: list[exp.Expression] = []
    if group is not None and group.args.get("all"):
        grouped = list(items)
    elif group is not None:
        for node in group.expressions:
            grouped.append(node)
            if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit():
                # GROUP BY 2 groups by that item of the select list; by a star's position MariaDB
                # groups by one of its columns only.
                if 0 < int(node.name) <= len(items) and not _is_star(items[int(node.name) - 1]):
                    grouped.append(items[int(node.name) - 1])
            elif isinstance(node, exp.Column) and not node.table and ascii_lower(node.name) in named:
                grouped.extend(
                    item.this for item in select.expressions
                    if isinstance(item, exp.Alias) and ascii_lower(item.alias) == ascii_lower(node.name)
                )  # fmt: skip
    for node in grouped:
        # A name inside a subquery can read the subquery's own FROM, so _same would take
        # (SELECT c.city FROM z) for (SELECT city FROM z), which reads z's city. Outside a subquery
        # every name in GROUP BY reads this SELECT's FROM or its outputs.
        query = node.find(exp.Query)
        if query is not None:
            return query, False
    having, order = select.args.get("having"), select.args.get("order")
    pending: list[tuple[exp.Expression, frozenset[str], bool]] = [(node, frozenset(), False) for node in items]
    pending += [(having, named, False)] if having is not None else []
    for key in order.expressions if order is not None else []:
        bare = isinstance(key, exp.Ordered) and isinstance(key.this, exp.Column) and not key.this.table
        pending.append((key.this, aliases, False) if bare else (key, named, False))
    while pending:
        node, outputs, inside = pending.pop(0)
        if any(_same(node, other) for other in grouped):
            continue
        # An aggregate of this SELECT reads every row of the group. One inside a subquery can belong
        # to the subquery, where a column of this SELECT is one row's value, so the check takes each
        # one there as the subquery's.
        if not inside and (
            isinstance(node, (exp.AggFunc, exp.Filter))
            or (isinstance(node, exp.Anonymous) and ascii_lower(str(node.name)) in SAME_AGGREGATES)
        ):
            continue
        if _is_star(node):
            return node, inside
        if isinstance(node, exp.Column):
            if node.table or ascii_lower(node.name) not in outputs:
                return node, inside
            continue
        query = isinstance(node, exp.Query)
        pending.extend(
            (child, frozenset() if query else outputs, inside or query) for child in node.iter_expressions()
        )
    return None


def _read_two_ways(
    select: exp.Select, sources: list[tuple[exp.Table, Table]]
) -> tuple[exp.Column, str | None] | None:
    """The first column name that databases can read two ways, with the clause naming it when more
    than one relation in the FROM can hold it, or None for a bare GROUP BY name one relation holds
    and an output of another expression carries too; None when there is none.

    MySQL and MariaDB read a bare GROUP BY name two relations hold as the output of that name when
    there is one: SELECT s.signed_up_on AS signed_up_on, c.signed_up_on AS place ... GROUP BY
    signed_up_on groups by the newsletter's dates and answers one customer's date in each, where
    DuckDB and Postgres refuse the name as ambiguous. Outside GROUP BY a name joined by USING or
    NATURAL is the left table's column under LEFT JOIN, so SELECT signed_up_on ... LEFT JOIN
    newsletter_signups s USING (signed_up_on) GROUP BY s.signed_up_on answers one customer's date,
    while _same takes the name for the grouped column. A name more than one relation could hold
    counts wherever GROUP BY, the select list, HAVING or ORDER BY names it, inside a subquery too,
    except a sort key that _ungrouped reads as an output name, which all four databases read from the
    select list first; MySQL and MariaDB kept an output spelled with the long s, ß or a ligature apart
    from the sort key spelled with plain letters, as ascii_lower does. With one relation
    holding a bare GROUP BY name, in parentheses or not, MySQL groups SELECT signed_up_on AS city,
    city AS place ... GROUP BY city, signed_up_on by signed_up_on alone and answers one row's city in
    each group, where DuckDB, Postgres and MariaDB group by both columns. Names match by _fold."""
    relations = _relations(select, sources)

    def holders(node: exp.Column) -> int:
        name = _fold(node.name)
        return sum(names is None or name in names for names in relations)

    group, having, order = select.args.get("group"), select.args.get("having"), select.args.get("order")
    outputs = frozenset(ascii_lower(item.alias) for item in select.expressions if isinstance(item, exp.Alias))
    places: list[tuple[str, exp.Expression]] = [("GROUP BY", node) for node in group.expressions] if group else []
    places += [("the select list", item) for item in select.expressions]
    places += [("HAVING", having)] if having is not None else []
    for key in order.expressions if order is not None else []:
        if not (isinstance(key.this, exp.Column) and not key.this.table and ascii_lower(key.this.name) in outputs):
            places.append(("ORDER BY", key))
    for place, expression in places:
        for node in expression.walk():
            if isinstance(node, exp.Column) and not node.table and not _is_star(node) and holders(node) > 1:
                return node, place
    for expression in group.expressions if group else []:
        # MySQL reads GROUP BY (city) as the bare name.
        node = expression.unnest()
        if not isinstance(node, exp.Column) or node.table or _is_star(node) or holders(node) == 0:
            continue
        for item in select.expressions:
            if (
                isinstance(item, exp.Alias)
                and _fold(item.alias) == _fold(node.name)
                and not _same(item.this.unnest(), node)
            ):
                return node, None
    return None


def _fold(name: str) -> str:
    """The name in a form two names share whenever MySQL or MariaDB could take one for the other.

    Both servers took a name in another case letter by letter for the same name, as CATÉGORIE for
    catégorie and the Kelvin sign for k, and took the dotted capital I for i (MariaDB only in output
    names); neither took an accented letter for a plain one, a ligature for its letters or ß for ss.
    casefold joins every pair of names lower case joins, and more such as ß and ss, once the dotted
    capital I, the one letter whose lower case is two letters, is i."""
    return name.replace("\u0130", "i").casefold()


def _relations(
    select: exp.Select, sources: list[tuple[exp.Table, Table]], fold: Callable[[str], str] = _fold,
) -> list[frozenset[str] | None]:
    """The column names each relation in this SELECT's own FROM, JOIN and LATERAL can hold, folded;
    None for one that could hold any name, as a subquery, a named parenthesized join, a CTE, a
    table function, a LATERAL or a table renamed with a column list can. A table holds the name of
    each part it serves, such as birth_date_year (parts.py), a column of the subquery the rewrite
    reads in the table's place."""
    tables = {id(node): table for node, table in sources}
    relations: list[frozenset[str] | None] = []
    for relation in _from_relations(select):
        table = tables.get(id(relation))
        alias = relation.args.get("alias")
        if table is None or (isinstance(alias, exp.TableAlias) and alias.args.get("columns")):
            relations.append(None)
        else:
            names = [column.name for column in table.columns] + [column.part_name for column in table.parts]
            relations.append(frozenset(fold(name) for name in names))
    return relations + [None] * len(select.args.get("laterals") or [])


def _from_relations(select: exp.Select) -> list[exp.Expression]:
    """The tables and subqueries in this SELECT's own FROM and JOIN, joins inside joins included, and
    those inside an unnamed parenthesized join at any depth in its place."""
    from_ = select.args.get("from_")
    pending = [from_.this] if from_ else []
    pending += [join.this for join in select.args.get("joins") or []]
    found = []
    while pending:
        relation = pending.pop(0)
        query = isinstance(relation.this, (exp.Select, exp.SetOperation))
        if isinstance(relation, exp.Subquery) and not query and not relation.alias:
            # sqlglot reads (orders o JOIN support_notes s ON TRUE) as an unnamed subquery around o,
            # where the servers read o and s as two relations of the outer SELECT.
            pending.append(relation.this)
        else:
            found.append(relation)
        # sqlglot hangs c of a JOIN b JOIN c ON x ON y on b's own joins.
        pending += [join.this for join in relation.args.get("joins") or []]
    return found


def held_names(
    select: exp.Select, sources: list[tuple[exp.Table, Table]], *, dialect: str | None = None,
) -> frozenset[str] | None:
    """The names held by the SELECT's relations, or None if a relation could hold an unknown name."""
    # PostgreSQL catalog columns already have their resolved spelling, including case preserved by quotes.
    relations = _relations(select, sources, lambda name: name) if dialect == "postgres" else _relations(select, sources)
    return None if None in relations else frozenset().union(*relations)


def _is_star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
        or isinstance(node, exp.Dot) and isinstance(node.expression, exp.Star)
    )


def _same(one: exp.Expression, other: exp.Expression) -> bool:
    """Whether two expressions are the same, as GROUP BY matches them: names in any case, and a
    column without a table name matching that column of any table."""
    if isinstance(one, exp.Column) and isinstance(other, exp.Column):
        tables = (ascii_lower(one.table), ascii_lower(other.table))
        return ascii_lower(one.name) == ascii_lower(other.name) and ("" in tables or tables[0] == tables[1])
    if type(one) is not type(other):
        return False
    for key in one.args.keys() | other.args.keys():
        mine, theirs = one.args.get(key), other.args.get(key)
        mine = mine if isinstance(mine, list) else [mine]
        theirs = theirs if isinstance(theirs, list) else [theirs]
        if len(mine) != len(theirs):
            return False
        for a, b in zip(mine, theirs):
            if isinstance(a, exp.Expression) and isinstance(b, exp.Expression):
                if not _same(a, b):
                    return False
            elif isinstance(a, str) and isinstance(b, str) and isinstance(one, (exp.Identifier, exp.Anonymous)):
                if ascii_lower(a) != ascii_lower(b):
                    return False
            elif (a or None) != (b or None):
                return False
    return True


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
