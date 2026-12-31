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


@dataclass(frozen=True)
class GroupExpansion:
    alias: exp.Identifier
    columns: tuple[str, ...]
    only: bool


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
    return _Projection(alias.this, table, served, unchanged)


def _relations(select: exp.Select) -> list[exp.Expression]:
    return [select.args["from_"].this, *(join.this for join in select.args.get("joins", []))]


def _binding(column: exp.Expression, owners: dict[str, str | None]) -> tuple[str, str] | None:
    if (not isinstance(column, exp.Column) or not isinstance(column.this, exp.Identifier)
            or column.db or column.catalog):
        return None
    qualifier = column.args.get("table")
    name = _name(column.this)
    alias = _name(qualifier) if qualifier is not None else owners.get(name)
    return (alias, name) if alias is not None else None


def group_additions(
    sql: str, tables: list[Table], confirm: Callable[[Table, list[str], str], str | None]
) -> list[GroupExpansion]:
    if " GROUP BY " not in sql or not any(c.primary for table in tables for c in table.columns):
        return []
    tree = parse_one(sql, read="postgres")
    if not isinstance(tree, exp.Select) or not tree.args.get("from_"):
        return []
    group = tree.args.get("group")
    if (not group or not group.expressions
            or any(value for key, value in group.args.items() if key != "expressions")
            or any(isinstance(item, (exp.GroupingSets, exp.Rollup, exp.Cube)) for item in group.expressions)):
        return []

    relations = _relations(tree)
    catalog = {(table.schema, table.name): table for table in tables}
    projections = {_name(p.alias): p for item in relations if (p := _projection(item, catalog)) is not None}
    owners: dict[str, str | None] = {}
    # Unknown sources may have a matching column, and USING and NATURAL JOIN merge names.
    if len(projections) == len(relations) and not any(
        join.args.get("using") or join.args.get("method") == "NATURAL" for join in tree.args.get("joins", [])
    ):
        for alias, projection in projections.items():
            for name in projection.served:
                owners[name] = None if name in owners else alias
    outputs = [item.this if isinstance(item, exp.Alias) else item for item in tree.expressions]
    has_star = any(output.is_star for output in outputs)
    grouped = set()
    for key in group.expressions:
        if not has_star and isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.this) <= len(outputs):
            key = outputs[int(key.this) - 1]
        if (found := _binding(key, owners)) is not None:
            grouped.add(found)

    selected = [bound for output in outputs if (bound := _binding(output, owners)) is not None]
    additions: list[GroupExpansion] = []
    for alias, projection in projections.items():
        keys = [c.name for c in projection.table.columns if c.primary]
        if not keys or not all(key in projection.unchanged and (alias, key) in grouped for key in keys):
            continue
        served = projection.served & {c.name for c in projection.table.columns}
        missing = tuple(dict.fromkeys(name for owner, name in selected
                                     if owner == alias and name in served and (owner, name) not in grouped))
        if missing and (kind := confirm(projection.table, keys, missing[0])) is not None:
            additions.append(GroupExpansion(projection.alias, missing, only=kind == "r"))
    return additions


def with_group_additions(sql: str, additions: list[GroupExpansion]) -> str:
    if not additions:
        return sql
    tree = parse_one(sql, read="postgres")
    group = tree.args["group"]
    parents = {_name(item.alias) for item in additions if item.only}
    # A child may attach under the probe's read lock; only the proven parent has the key.
    for relation in _relations(tree):
        alias = relation.args.get("alias")
        if isinstance(relation, exp.Subquery) and isinstance(alias, exp.TableAlias) and _name(alias.this) in parents:
            relation.this.args["from_"].this.set("only", True)
    for item in additions:
        for name in item.columns:
            column = exp.Column(this=exp.to_identifier(name, quoted=True), table=item.alias.copy())
            if column not in group.expressions:
                group.append("expressions", column)
    return tree.sql(dialect="postgres")


def confirm_group_key(cursor, table: Table, keys: list[str], dependent: str) -> str | None:
    base = exp.Table(this=exp.to_identifier(table.name, quoted=True), db=exp.to_identifier(table.schema, quoted=True))
    parent = base.copy()
    parent.set("only", True)
    witness = (exp.select("1").from_(parent).group_by(*(exp.column(key, quoted=True) for key in keys))
               .having(exp.Is(this=exp.column(dependent, quoted=True), expression=exp.Null())).limit(0))
    # Postgres checks the dependency during parsing, even though LIMIT 0 reads no rows.
    # With ordinary inheritance, a parent's key does not constrain its children's rows.
    row = cursor.execute(
        "SELECT c.relkind FROM pg_catalog.pg_class AS c WHERE c.oid = pg_catalog.to_regclass($1) "
        "AND (c.relkind = 'p' OR (c.relkind = 'r' AND NOT c.relhassubclass)) "
        f"AND NOT EXISTS ({witness.sql(dialect='postgres')})",
        [base.sql(dialect="postgres")],
    ).fetchone()
    return row[0] if row else None
