"""Direct SQL inputs for the graph, independent of the personal-column check."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.schema import MappingSchema

if TYPE_CHECKING:
    from .flow import Node

Inputs = frozenset[tuple[str, str]] | None


def direct_columns(nodes: list[Node], dialect_name: str | None) -> dict[str, list[dict]]:
    """Walk dbt nodes upstream first so models can use their parents' output names."""
    dialect = Dialect.get_or_raise(dialect_name)
    names: dict[str, list[str]] = {}
    graph = {}
    by_id = {node.unique_id: node for node in nodes}
    for node in nodes:
        columns: dict[str, Inputs] = dict.fromkeys(
            node.columns, frozenset() if node.resource_type in ("source", "seed") else None
        )
        if node.resource_type == "model" and node.language == "sql" and node.sql:
            parents = [by_id[key] for key in node.depends_on if key in by_id]
            columns.update(_QueryInputs(dialect, parents, names).outputs(node.sql))
        names[node.unique_id] = list(columns)
        graph[node.unique_id] = [
            {"column": name, "from": None if inputs is None else [
                {"node": parent, "column": column} for parent, column in sorted(inputs)
            ]}
            for name, inputs in columns.items()
        ]
    return graph


def _merge(parts: Iterable[Inputs]) -> Inputs:
    inputs: set[tuple[str, str]] = set()
    for part in parts:
        if part is None:
            return None
        inputs.update(part)
    return frozenset(inputs)


class _QueryInputs:
    def __init__(self, dialect: Dialect, parents: list[Node], names: dict[str, list[str]]):
        self.dialect = dialect
        self.parents = parents
        self.names = names
        self.relations: dict[str, tuple[str, dict[str, str]]] = {}
        self.memo: dict[tuple[Scope, int, bool], Inputs] = {}
        self.unnamed: set[str] = set()

    def outputs(self, sql: str) -> dict[str, Inputs]:
        try:
            tree = sqlglot.parse_one(sql, read=self.dialect)
        except SqlglotError:
            return {}
        if not isinstance(tree, exp.Query):
            return {}
        known: dict[str, Inputs] = dict.fromkeys(
            p.output_name for p in tree.selects if isinstance(p, (exp.Alias, exp.Column)) and not p.is_star
        )
        try:
            scope = build_scope(tree)
            if scope is None:
                return known
            self._hide_unnamed(tree, scope)
            for column in tree.find_all(exp.Column):
                if not column.table:
                    column.meta["flow_unqualified"] = True
            schema = self._bind_tables(scope)
            tree = qualify(tree, dialect=self.dialect, schema=schema, allow_partial_qualification=True,
                           validate_qualify_columns=False)
            scope = build_scope(tree)
            if scope is None:
                return known
            projections = [self._name(p) for p in scope.expression.selects]
            counts = Counter(projections)
            return {
                name: self._projection(scope, i) if counts[name] == 1 else None
                for i, name in enumerate(projections) if name
            }
        except (SqlglotError, RecursionError):
            return known

    def _name(self, projection: exp.Expr) -> str:
        name = projection.output_name
        return name if not projection.is_star and name not in self.unnamed else ""

    def _hide_unnamed(self, tree: exp.Expr, scope: Scope) -> None:
        # The qualifier can use literal text as a default name, then expose it in a downstream star.
        used = {self._identifier(i.name) for i in tree.find_all(exp.Identifier)}
        used.update(self._identifier(name) for parent in self.parents for name in self.names.get(parent.unique_id, []))
        index = 0
        for inner in scope.traverse():
            if not isinstance(inner.expression, exp.Select):
                continue
            for projection in inner.expression.selects:
                if isinstance(projection, (exp.Alias, exp.Column)) or projection.is_star:
                    continue
                while (key := f"__flow_unnamed_{index}") in used:
                    index += 1
                self.unnamed.add(key)
                index += 1
                replacement = exp.Alias(alias=exp.to_identifier(key, quoted=True))
                projection.replace(replacement)
                replacement.set("this", projection)

    def _identifier(self, value: str) -> str:
        return self.dialect.normalize_identifier(exp.to_identifier(value, quoted=True)).name

    def _bind_tables(self, scope: Scope) -> MappingSchema:
        schema = MappingSchema(dialect=self.dialect, normalize=False)
        tables = {
            id(source): source for inner in scope.traverse()
            for _, source in inner.selected_sources.values()
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
        }
        used_names = {self._identifier(table.name) for table in scope.expression.find_all(exp.Table)}
        index = 0
        for table in tables.values():
            name, schema_name, catalog = (
                self.dialect.normalize_identifier(part.copy()).name if isinstance(part, exp.Identifier) else ""
                for part in (table.this, table.args.get("db"), table.args.get("catalog"))
            )
            matches = [parent for parent in self.parents if self._identifier(parent.name) == name
                       and (not schema_name or self._identifier(parent.schema) == schema_name)
                       and (not catalog or self._identifier(parent.database) == catalog)]
            # A placeholder separates same-named relations and leaves unmatched relations without a schema.
            while (key := f"__flow_table_{index}") in used_names:
                index += 1
            index += 1
            if not table.args.get("alias"):
                table.set("alias", exp.TableAlias(this=table.this.copy()))
            table.set("this", exp.to_identifier(key, quoted=True))
            table.set("db", None)
            table.set("catalog", None)
            alias = table.args["alias"]
            if len(matches) == 1 and not table.args.get("pivots") and not alias.columns:
                parent = matches[0].unique_id
                columns = {self._identifier(col): col for col in self.names.get(parent, [])}
                self.relations[key] = (parent, columns)
                if columns:
                    schema.add_table(table, dict.fromkeys(columns, "UNKNOWN"))
        return schema

    def _projection(self, scope: Scope, index: int, *, by_position: bool = False) -> Inputs:
        key = (scope, index, by_position)
        if key not in self.memo:
            self.memo[key] = None  # a recursive CTE cannot resolve through its own active projection
            query = scope.expression
            if isinstance(query, exp.SetOperation):
                if not query.args.get("by_name"):
                    self.memo[key] = _merge(
                        self._projection(arm, index, by_position=True) for arm in scope.set_operation_scopes
                    )
            elif isinstance(query, exp.Select) and index < len(query.selects):
                projection = query.selects[index]
                if not projection.is_star and not (by_position and any(p.is_star for p in query.selects[:index])):
                    self.memo[key] = self._expression(projection, scope)
        return self.memo[key]

    def _expression(self, expression: exp.Expr, scope: Scope) -> Inputs:
        if isinstance(expression, exp.Column):
            return self._column(expression, scope)
        if isinstance(expression, (exp.TableColumn, exp.Pseudocolumn)):
            return None
        if isinstance(expression, exp.Query):
            query = expression.unnest()
            child = next((s for s in scope.subquery_scopes if s.expression is query), None)
            if child is None or len(child.expression.selects) != 1:
                return None
            return self._projection(child, 0)
        return _merge(self._expression(child, scope) for child in expression.iter_expressions())

    def _column(self, column: exp.Column, scope: Scope) -> Inputs:
        if column.is_star or not column.table or column.db or column.catalog:
            return None
        current: Scope | None = scope
        while current is not None:
            sources = {alias: source for alias, (_, source) in current.selected_sources.items()}
            if column.meta.get("flow_unqualified") and any(not self._has_columns(src) for src in sources.values()):
                return None
            if column.table in sources:
                source = sources[column.table]
                if isinstance(source, Scope):
                    projections = source.expression.selects
                    positions = [i for i, p in enumerate(projections) if self._name(p) == column.name]
                    if len(positions) != 1 or any(p.is_star for p in projections):
                        return None
                    return self._projection(source, positions[0])
                if isinstance(source, exp.Table) and source.name in self.relations:
                    parent, names = self.relations[source.name]
                    name = names.get(column.name)
                    return frozenset({(parent, name)}) if name is not None else None
                return None
            current = current.parent if current.can_be_correlated else None
        return None

    def _has_columns(self, source: Scope | exp.Expr) -> bool:
        if isinstance(source, Scope):
            return bool(source.expression.selects) and all(self._name(p) for p in source.expression.selects)
        return isinstance(source, exp.Table) and source.name in self.relations and bool(self.relations[source.name][1])
