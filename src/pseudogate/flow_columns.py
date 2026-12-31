"""Direct SQL inputs for the graph, independent of the personal-column check."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import count, product
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify_columns import qualify_columns
from sqlglot.optimizer.qualify_tables import qualify_tables
from sqlglot.optimizer.resolver import Resolver
from sqlglot.optimizer.scope import Scope, build_scope, find_all_in_scope
from sqlglot.schema import MappingSchema

if TYPE_CHECKING:
    from .flow import Node

Inputs = frozenset[tuple[str, str]] | None
RelationPath = tuple[str, str, str]


@dataclass
class _PreviewColumns:
    paths: dict[str, RelationPath]
    refresh: set[str]
    edited: str
    signatures: dict[tuple, int]
    unknown_shapes: set[str] = field(default_factory=set)
    definitions: dict[str, int] = field(default_factory=dict)


@dataclass
class _Projections:
    expressions: list[exp.Expr]
    positions: dict[str, int | None]
    first_star: int


def _column_key(dialect: Dialect, name: str) -> str:
    return dialect.normalize_identifier(exp.to_identifier(name, quoted=True)).name


def _relation_key(table: exp.Table, dialect: str | Dialect | None) -> RelationPath:
    normalized = normalize_identifiers(table.copy(), dialect=dialect)
    return normalized.name, normalized.db, normalized.catalog


def _node_relation(node: Node, dialect: Dialect) -> RelationPath:
    return _relation_key(exp.Table(this=exp.to_identifier(node.name, quoted=True),
                                   db=exp.to_identifier(node.schema, quoted=True),
                                   catalog=exp.to_identifier(node.database, quoted=True)), dialect)


def _relation_matches(table: RelationPath, path: RelationPath) -> bool:
    name, schema, catalog = table
    return name == path[0] and (not schema or schema == path[1]) and (not catalog or catalog == path[2])


@dataclass(frozen=True)
class _CallBinding:
    node_id: str


def _bound_relation(table: exp.Table, node_id: str, path: RelationPath, *, preview: bool) -> bool:
    # SQLGlot accepts comment metadata, but only the resolver can attach a typed binding.
    resolved = table.meta.get("flow_dbt_id") if preview else None
    if isinstance(resolved, _CallBinding):
        return resolved.node_id == node_id
    return _relation_matches((table.name, table.db, table.catalog), path)


def _set_names(scope: Scope, schema: MappingSchema) -> list[str]:
    query = scope.expression
    columns = Resolver(scope, schema).get_source_columns_from_set_op(query)
    if query.kind == "INNER" and not query.args.get("on"):
        # The resolver uses a set intersection; keep the order of the left operand's headings.
        matched = set(columns)
        return [name for name in query.named_selects if name in matched]
    return columns


def direct_columns(nodes: list[Node], dialect_name: str | None, *,
                   preview: _PreviewColumns | None = None) -> dict[str, list[dict]]:
    """Walk dbt nodes upstream first so models can use their parents' output names."""
    dialect = Dialect.get_or_raise(dialect_name)
    names: dict[str, list[str]] = {}
    graph = {}
    by_id = {node.unique_id: node for node in nodes}
    for node in nodes:
        root_inputs = frozenset() if node.resource_type in ("source", "seed") else None
        columns: dict[str, tuple[str, Inputs]] = {
            _column_key(dialect, name): (name, root_inputs) for name in node.columns
        }
        if node.resource_type == "model" and node.language == "sql" and node.sql:
            parents = [by_id[key] for key in dict.fromkeys(node.depends_on) if key in by_id]
            query = _QueryInputs(dialect, parents, names, preview)
            outputs = query.outputs(node.preview_query if node.preview_query is not None else node.sql)
            if preview is not None:
                if not query.complete:
                    preview.unknown_shapes.add(node.unique_id)
                elif node.unique_id in preview.refresh:
                    # Old YAML names are hints only when the proposed shape cannot be established.
                    output_keys = {_column_key(dialect, name) for name in outputs}
                    columns = {key: value for key, value in columns.items() if key in output_keys}
                if node.unique_id == preview.edited:
                    preview.definitions = query.definitions(preview.signatures)
            for name, inputs in outputs.items():
                key = _column_key(dialect, name)
                spelling = columns[key][0] if key in columns else name
                columns[key] = (spelling, inputs)
        elif preview is not None and (node.resource_type == "model" or not columns):
            preview.unknown_shapes.add(node.unique_id)
        names[node.unique_id] = [name for name, _ in columns.values()]
        graph[node.unique_id] = [
            {"column": name, "from": None if inputs is None else [
                {"node": parent, "column": column} for parent, column in sorted(inputs)
            ]}
            for name, inputs in columns.values()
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
    def __init__(self, dialect: Dialect, parents: list[Node], names: dict[str, list[str]],
                 preview: _PreviewColumns | None):
        self.dialect = dialect
        self.parents = parents
        self.names = names
        self.paths = preview.paths if preview else None
        self.unknown_shapes = preview.unknown_shapes if preview else set()
        self.scope: Scope | None = None
        self.complete = False
        self.schema = MappingSchema(dialect=dialect, normalize=False)
        self.relations: dict[str, tuple[str, dict[str, str]]] = {}
        self.memo: dict[tuple[Scope, int, bool], Inputs] = {}
        self.projections: dict[Scope, _Projections] = {}
        self.join_sides: dict[Scope, dict[str, str]] = {}
        self.unnamed: set[str] = set()

    def outputs(self, sql: str | exp.Expr) -> dict[str, Inputs]:
        try:
            tree = sql.copy() if isinstance(sql, exp.Expr) else sqlglot.parse_one(sql, read=self.dialect)
            if self.paths is not None:
                tree = tree.unnest()
        except SqlglotError:
            return {}
        if not isinstance(tree, exp.Query):
            return {}
        known: dict[str, Inputs] = dict.fromkeys(
            p.unnest().output_name for p in tree.selects
            if isinstance(p.unnest(), (exp.Alias, exp.Column)) and not p.unnest().is_star
        )
        try:
            tree = normalize_identifiers(tree, dialect=self.dialect, store_original_column_identifiers=True)
            for table in tree.find_all(exp.Table):
                if not table.alias:
                    table.meta["flow_implicit_alias"] = True
            # Resolve qualified column paths against their original table paths, before introducing placeholders.
            tree = qualify_tables(tree, dialect=self.dialect)
            scope = build_scope(tree)
            if scope is None:
                return known
            self._bind_short_qualifiers(scope)
            self._hide_unnamed(tree, scope)
            for column in tree.find_all(exp.Column):
                if not column.table:
                    column.meta["flow_unqualified"] = True
            for join in tree.find_all(exp.Join):
                if join.args.get("using") or join.method == "NATURAL":
                    join.meta["flow_merged_key"] = True
            for expression in tree.find_all(exp.Coalesce):
                expression.meta["flow_explicit"] = True
            self._bind_tables(scope)
            tree = qualify_columns(tree, self.schema, allow_partial_qualification=True)
            scope = build_scope(tree)
            if scope is None:
                return known
            projections = self._selects(scope)
            outputs = {name: self._projection(scope, index) if index is not None else None
                       for name, index in projections.positions.items()}
            self.scope = scope
            self.complete = projections.first_star == len(projections.expressions) == len(outputs)
            return outputs
        except (SqlglotError, RecursionError):
            return known

    def _name(self, projection: exp.Expr) -> str:
        name = projection.output_name
        return name if not projection.is_star and name not in self.unnamed else ""

    def _bind_short_qualifiers(self, scope: Scope) -> None:
        for inner in scope.traverse():
            paths: dict[tuple[str, str], exp.Identifier | None] = {}
            for _, table in inner.selected_sources.values():
                if isinstance(table, exp.Table) and table.meta.get("flow_implicit_alias"):
                    path = (table.db, table.name)
                    paths[path] = None if path in paths else table.args["alias"].this
            for column in inner.local_columns:
                if column.db and not column.catalog and (alias := paths.get((column.db, column.table))):
                    column.set("db", None)
                    column.set("table", alias.copy())

    def _hide_unnamed(self, tree: exp.Expr, scope: Scope) -> None:
        # The qualifier can use literal text as a default name, then expose it in a downstream star.
        used = {_column_key(self.dialect, i.name) for i in tree.find_all(exp.Identifier)}
        used.update(_column_key(self.dialect, name)
                    for parent in self.parents for name in self.names.get(parent.unique_id, []))
        keys = (f"__flow_unnamed_{index}" for index in count())

        def hidden_name() -> exp.Identifier:
            key = next(key for key in keys if key not in used)
            self.unnamed.add(key)
            return exp.to_identifier(key, quoted=True)

        for pivot in tree.find_all(exp.Pivot):
            headings = pivot.args.get("columns") or []
            if not headings or pivot.unpivot:
                continue
            # SQLGlot orders pivot headings by the product of IN values, then aggregate names.
            fields = [field.expressions for field in pivot.fields
                      if field.expressions and not isinstance(field.expressions[0], exp.PivotAny)]
            allowed = []
            for values in product(*fields):
                aliases = [value.alias for value in values if isinstance(value, exp.PivotAlias)
                           and isinstance(value.args.get("alias"), exp.Identifier)]
                names: set[str] = set()
                if aliases and len(aliases) == len(values):
                    label = "_".join(aliases)
                    names.add(label)
                    for aggregate in pivot.expressions:
                        if aggregate.alias:
                            parts = (aggregate.alias, label) if pivot.args.get("prefixed_pivot_columns") else (
                                label, aggregate.alias
                            )
                            names.add("_".join(parts))
                allowed.append(names)
            repeats, remainder = divmod(len(headings), len(allowed))
            pivot.set("columns", [
                heading if repeats and not remainder and heading.name in allowed[index // repeats] else hidden_name()
                for index, heading in enumerate(headings)
            ])
        for inner in scope.traverse():
            if not isinstance(inner.expression, exp.Select):
                continue
            for projection in inner.expression.selects:
                if isinstance(projection.unnest(), (exp.Alias, exp.Column)) or projection.unnest().is_star:
                    if projection.unnest() is not projection:
                        projection.replace(projection.unnest())
                    continue
                replacement = exp.Alias(alias=hidden_name())
                projection.replace(replacement)
                replacement.set("this", projection)

    def _bind_tables(self, scope: Scope) -> None:
        tables = {
            id(source): source for inner in scope.traverse()
            for _, source in inner.selected_sources.values()
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
        }
        used_names = {i.name for i in scope.expression.find_all(exp.Identifier)}
        paths = [(parent, self.paths[parent.unique_id] if self.paths is not None else _node_relation(parent, self.dialect))
                 for parent in self.parents]
        index = 0
        for table in tables.values():
            matches = [parent for parent, path in paths
                       if _bound_relation(table, parent.unique_id, path, preview=self.paths is not None)]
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
            if len(matches) == 1 and not alias.columns:
                parent = matches[0].unique_id
                columns = {_column_key(self.dialect, col): col for col in self.names.get(parent, [])}
                self.relations[key] = (parent, columns)
                if columns and parent not in self.unknown_shapes:
                    self.schema.add_table(table, dict.fromkeys(columns, "UNKNOWN"))

    def _selects(self, scope: Scope) -> _Projections:
        cached = self.projections.get(scope)
        if cached is not None:
            return cached
        query = scope.expression
        if isinstance(query, exp.SetOperation):
            if not query.args.get("by_name"):
                return self._selects(scope.set_operation_scopes[0])
            columns = _set_names(scope, self.schema)
            names = [name for name in dict.fromkeys(columns) if name and name != "*" and name not in self.unnamed]
            expressions: list[exp.Expr] = [exp.column(name) for name in names]
            # A BY NAME modifier can omit the star from its output list without resolving that arm's schema.
            arms = map(self._selects, scope.set_operation_scopes)
            if "*" in columns or any(arm.first_star < len(arm.expressions) for arm in arms):
                expressions.append(exp.Star())
            positions = {name: index for index, name in enumerate(names)} if self.paths is not None else dict.fromkeys(names)
            projections = _Projections(expressions, positions, len(names))
            self.projections[scope] = projections
            return projections
        expressions = []
        for projection in query.selects:
            # One unknown star can stop the qualifier expanding unrelated, fully known stars.
            if isinstance(projection, exp.Column) and projection.is_star and not any(projection.this.args.values()):
                selected = scope.selected_sources.get(projection.table)
                if selected is not None and (names := self._source_names(selected[1])):
                    expressions.extend(exp.column(name, table=projection.table) for name in names)
                    continue
            expressions.append(projection)
        positions: dict[str, int | None] = {}
        first_star = len(expressions)
        for index, expression in enumerate(expressions):
            if expression.is_star:
                first_star = min(first_star, index)
            if name := self._name(expression):
                positions[name] = index if name not in positions else None
        projections = _Projections(expressions, positions, first_star)
        self.projections[scope] = projections
        return projections

    def _source_names(self, source: Scope | exp.Expr) -> Iterable[str]:
        if isinstance(source, Scope):
            projections = self._selects(source)
            if len(projections.positions) == len(projections.expressions):
                return projections.positions.keys()
        elif isinstance(source, exp.Table) and source.name in self.relations:
            parent, columns = self.relations[source.name]
            if parent not in self.unknown_shapes:
                return columns.keys()
        return ()

    def _projection(self, scope: Scope, index: int, *, by_position: bool = False) -> Inputs:
        key = (scope, index, by_position)
        if key not in self.memo:
            self.memo[key] = None  # a recursive CTE cannot resolve through its own active projection
            query = scope.expression
            if isinstance(query, exp.SetOperation):
                if query.args.get("by_name"):
                    if self.paths is not None and (named := self._named_arms(scope, index)) is not None:
                        self.memo[key] = _merge(self._projection(arm, position) for arm, position in named)
                else:
                    arms = scope.set_operation_scopes
                    # The right arm of EXCEPT or INTERSECT selects rows; the left arm supplies the values.
                    self.memo[key] = _merge(
                        self._projection(arm, index, by_position=True)
                        for arm in (arms if isinstance(query, exp.Union) else arms[:1])
                    )
            elif isinstance(query, exp.Select):
                projections = self._selects(scope)
                if index < len(projections.expressions) and (not by_position or index < projections.first_star):
                    self.memo[key] = self._expression(projections.expressions[index], scope)
        return self.memo[key]

    def _named_arms(self, scope: Scope, index: int) -> list[tuple[Scope, int]] | None:
        outputs = self._selects(scope)
        if index >= outputs.first_star:
            return None
        name = outputs.expressions[index].output_name
        arms = scope.set_operation_scopes
        known = []
        for arm in (arms if isinstance(scope.expression, exp.Union) else arms[:1]):
            projections = self._selects(arm)
            if projections.first_star < len(projections.expressions):
                return None
            if name in projections.positions:
                position = projections.positions[name]
                if position is None:
                    return None
                known.append((arm, position))
        return known or None

    def _expression(self, expression: exp.Expr, scope: Scope) -> Inputs:
        if isinstance(expression, exp.Column):
            return self._column(expression, scope)
        if isinstance(expression, (exp.TableColumn, exp.Pseudocolumn, exp.Star)):
            return None
        if isinstance(expression, exp.Count) and isinstance(expression.this, exp.Star):
            return _merge(self._expression(child, scope) for child in expression.iter_expressions()
                          if child is not expression.this)
        if isinstance(expression, exp.Exists):
            return frozenset()
        if isinstance(expression, exp.Query):
            query = expression.unnest()
            child = next((s for s in scope.subquery_scopes if s.expression is query), None)
            if child is None or len(self._selects(child).expressions) != 1:
                return None
            return self._projection(child, 0, by_position=True)
        if isinstance(expression, exp.Coalesce) and not expression.meta.get("flow_explicit"):
            return self._merged_key(expression, scope)
        return _merge(self._expression(child, scope) for child in expression.iter_expressions())

    def definitions(self, signatures: dict[tuple, int]) -> dict[str, int]:
        """Compare value projections, including those reached through nested scopes."""
        memo: dict[tuple[Scope, int], int | None] = {}

        def definition(scope: Scope, index: int) -> int | None:
            key = (scope, index)
            if key in memo:
                return memo[key]
            memo[key] = None
            query = scope.expression
            if isinstance(query, exp.SetOperation):
                arms = scope.set_operation_scopes
                if query.args.get("by_name"):
                    named = self._named_arms(scope, index)
                    if named is None:
                        return None
                    children = tuple(definition(arm, position) for arm, position in named)
                else:
                    children = tuple(definition(arm, index) for arm in (arms if isinstance(query, exp.Union) else arms[:1]))
                if None in children:
                    return None
                signature = (type(query), children)
            else:
                projections = self._selects(scope)
                if index >= projections.first_star:
                    return None
                expr = projections.expressions[index].unalias().unnest()
                children = []
                for column in find_all_in_scope(expr, exp.Column):
                    source = self._column_source(column, scope)
                    if isinstance(source, Scope):
                        child_index = self._selects(source).positions.get(column.name)
                        if child_index is None or (child := definition(source, child_index)) is None:
                            return None
                        children.append(child)
                signature = (expr, tuple(children))
            # Intern subexpressions instead of copying SQL or recursively expanding reused CTEs.
            memo[key] = signatures.setdefault(signature, len(signatures))
            return memo[key]

        if self.scope is None:
            return {}
        try:
            return {_column_key(self.dialect, name): value for name, index in self._selects(self.scope).positions.items()
                    if index is not None and (value := definition(self.scope, index)) is not None}
        except (SqlglotError, RecursionError):
            return {}

    def _merged_key(self, expression: exp.Coalesce, scope: Scope) -> Inputs:
        columns = list(expression.iter_expressions())
        if not columns or not isinstance(columns[0], exp.Column):
            return None
        if scope not in self.join_sides:
            self.join_sides[scope] = {
                join.alias_or_name: join.side for join in scope.expression.args.get("joins", [])
                if join.meta.get("flow_merged_key")
            }
        sides = self.join_sides[scope]
        selected = [columns[0]]
        for column in columns[1:]:
            if not isinstance(column, exp.Column) or column.name != selected[0].name:
                return None
            side = sides.get(column.table)
            if side is None:
                return None
            if side == "RIGHT":
                selected = [column]
            elif side == "FULL":
                selected.append(column)
        return _merge(self._column(column, scope) for column in selected)

    def _column_source(self, column: exp.Column, scope: Scope) -> Scope | exp.Expr | None:
        if column.is_star or not column.table or column.db or column.catalog:
            return None
        current: Scope | None = scope
        while current is not None:
            sources = current.selected_sources
            if column.meta.get("flow_unqualified") and any(not self._source_names(src) for _, src in sources.values()):
                return None
            if column.table in sources:
                return sources[column.table][1]
            current = current.parent if current.can_be_correlated else None
        return None

    def _column(self, column: exp.Column, scope: Scope) -> Inputs:
        source = self._column_source(column, scope)
        if isinstance(source, Scope):
            projections = self._selects(source)
            index = projections.positions.get(column.name)
            if index is not None and projections.first_star == len(projections.expressions):
                return self._projection(source, index)
        if isinstance(source, exp.Table) and source.name in self.relations and not source.args.get("pivots"):
            parent, names = self.relations[source.name]
            name = names.get(column.name)
            if name is not None:
                return frozenset({(parent, name)})
        return None
