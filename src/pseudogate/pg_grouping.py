"""Restore primary-key grouping across pseudogate's Postgres table projections."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlglot import exp, parse_one

from .catalog import Table, normalize


@dataclass(frozen=True)
class _Projection:
    alias: exp.Identifier
    table: Table
    served: frozenset[str]
    unchanged: frozenset[str]


def _name(identifier: exp.Identifier) -> str:
    return normalize(identifier, "postgres")


def _projection(relation: exp.Expression, tables: dict[tuple[str, str], Table]) -> _Projection | None:
    if not isinstance(relation, exp.Subquery) or not isinstance(relation.this, exp.Select):
        return None
    alias = relation.args.get("alias")
    if not isinstance(alias, exp.TableAlias) or alias.columns or not isinstance(alias.this, exp.Identifier):
        return None
    select = relation.this
    # Only a served projection has a direct catalog table here. A table inside a user
    # subquery has already been wrapped; an unqualified CTE is not a catalog table.
    source = select.args.get("from_")
    base = source.this if source else None
    if (not isinstance(base, exp.Table) or not base.db or base.catalog or base.alias
            or any(value for key, value in base.args.items() if key not in ("this", "db"))
            or any(value for key, value in select.args.items() if key not in ("from_", "expressions"))):
        return None
    table = tables.get((_name(base.args["db"]), _name(base.this)))
    if table is None:
        return None
    served = frozenset(_name(identifier) for item in select.expressions
                       if isinstance(item, (exp.Column, exp.Alias))
                       and isinstance(identifier := item.args.get("alias", item.this), exp.Identifier))
    unchanged = frozenset(_name(item.this) for item in select.expressions
                          if isinstance(item, exp.Column) and isinstance(item.this, exp.Identifier))
    return _Projection(alias.this, table, served & {c.name for c in table.columns}, unchanged)


def _binding(column: exp.Expression, unqualified: str | None) -> tuple[str, str] | None:
    if (not isinstance(column, exp.Column) or not isinstance(column.this, exp.Identifier)
            or column.db or column.catalog):
        return None
    qualifier = column.args.get("table")
    alias = _name(qualifier) if qualifier is not None else unqualified
    return (alias, _name(column.this)) if alias is not None else None


def group_additions(
    sql: str, tables: list[Table], confirm: Callable[[Table, list[str], str], bool]
) -> list[exp.Column]:
    if " GROUP BY " not in sql or not any(c.primary for table in tables for c in table.columns):
        return []
    tree = parse_one(sql, read="postgres")
    if not isinstance(tree, exp.Select) or not tree.args.get("from_"):
        return []
    group = tree.args.get("group")
    if not group or not group.expressions or any(value for key, value in group.args.items() if key != "expressions"):
        return []

    relations = [tree.args["from_"].this, *(join.this for join in tree.args.get("joins", []))]
    catalog = {(table.schema, table.name): table for table in tables}
    projections = {_name(p.alias): p for item in relations if (p := _projection(item, catalog)) is not None}
    unqualified = next(iter(projections), None) if len(relations) == 1 else None
    outputs = [item.this if isinstance(item, exp.Alias) else item for item in tree.expressions]
    has_star = any(output.is_star for output in outputs)
    grouped = set()
    for key in group.expressions:
        if not has_star and isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.this) <= len(outputs):
            key = outputs[int(key.this) - 1]
        if (found := _binding(key, unqualified)) is not None:
            grouped.add(found)

    selected = [bound for output in outputs if (bound := _binding(output, unqualified)) is not None]
    additions: list[exp.Column] = []
    for alias, projection in projections.items():
        keys = [c.name for c in projection.table.columns if c.primary]
        if not keys or not all(key in projection.unchanged and (alias, key) in grouped for key in keys):
            continue
        missing = dict.fromkeys(name for owner, name in selected
                                if owner == alias and name in projection.served and (owner, name) not in grouped)
        if not missing or not confirm(projection.table, keys, next(iter(missing))):
            continue
        additions.extend(exp.Column(this=exp.to_identifier(name, quoted=True), table=projection.alias.copy())
                         for name in missing)
    return additions


def with_group_additions(sql: str, additions: list[exp.Column]) -> str:
    tree = parse_one(sql, read="postgres")
    group = tree.args["group"]
    for column in additions:
        if column not in group.expressions:
            group.append("expressions", column.copy())
    return tree.sql(dialect="postgres")


def confirm_group_key(cursor, table: Table, keys: list[str], dependent: str) -> bool:
    base = exp.Table(this=exp.to_identifier(table.name, quoted=True), db=exp.to_identifier(table.schema, quoted=True))
    witness = (exp.select("1").from_(base).group_by(*(exp.column(key, quoted=True) for key in keys))
               .having(exp.Is(this=exp.column(dependent, quoted=True), expression=exp.Null())).limit(0))
    # Postgres checks the dependency during parsing, even though LIMIT 0 reads no rows.
    # With ordinary inheritance, a parent's key does not constrain its children's rows.
    row = cursor.execute(
        "SELECT c.relkind = 'p' OR NOT c.relhassubclass FROM pg_catalog.pg_class AS c "
        f"WHERE c.oid = pg_catalog.to_regclass($1) AND NOT EXISTS ({witness.sql(dialect='postgres')})",
        [base.sql(dialect="postgres")],
    ).fetchone()
    return bool(row and row[0])
