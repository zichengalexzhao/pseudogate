"""The shared input, verdict and page of a marked SELECT."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache

from sqlglot import exp
from sqlglot.optimizer.qualify_columns import Resolver
from sqlglot.optimizer.scope import Scope, ScopeType, build_scope
from sqlglot.schema import MappingSchema

from . import groups
from .catalog import ascii_lower, normalize

_CORRELATED = "pseudogate_outer_column"
_OUTER_AGGREGATE = "pseudogate_outer_aggregate"
_AGGREGATE = "pseudogate_aggregate_occurrence"
_OUTPUT = "pseudogate_output_occurrence"


@dataclass(frozen=True)
class _Binding:
    slot: int = 0


def _binding(node: exp.Expression, key: str) -> _Binding | None:
    # Copies carry the typed binding, but SQLGlot can also populate metadata from request comments.
    value = node.meta.get(key)
    return value if isinstance(value, _Binding) else None


def _slot(node: exp.Expression, key: str) -> int:
    value = _binding(node, key)
    assert value is not None
    return value.slot


def rewrite(
    tree: exp.Select, marked: list[groups.Marked], dialect: str, held: frozenset[str] | None,
) -> tuple[exp.Query, tuple[groups.Count, ...], int]:
    counts = groups.people_counts(marked)
    return _Grouped(tree, marked, dialect, held).statement(counts), counts, 1


class _Grouped:
    def __init__(
        self, tree: exp.Select, marked: list[groups.Marked], dialect: str,
        held: frozenset[str] | None,
    ):
        self.tree, self.dialect = tree, dialect
        prefix = "pseudogate_group"
        identifiers = {ascii_lower(node.name) for node in tree.find_all(exp.Identifier)}
        while any(name.startswith(prefix) for name in identifiers):
            prefix += "_"
        self.prefix = prefix
        self.input, self.members, self.stats = (self._stage(name) for name in ("input", "members", "stats"))
        self.ready, self.outputs, self.bad, self.page, self.late = (
            self._stage(name) for name in ("ready", "outputs", "bad", "page", "late")
        )
        self.sample, self.sorted = self._stage("sample"), self._stage("sorted")
        self.values = [item.unalias() for item in tree.expressions]
        _mark_correlations(tree, dialect)
        checked = []
        for index, value in enumerate(self.values):
            if any(_columns_outside_aggregates(value)):
                value.meta[_OUTPUT] = _Binding(index)
                checked.append(value)
        self.checked = checked
        having = tree.args.get("having")
        order = tree.args.get("order")
        original = [*self.values, *(key.this for key in order.expressions)] if order is not None else list(self.values)
        if having is not None:
            original = [*original, having.this]
        # AST copies keep the occurrence marker when replacing an alias or ordinal. SQL text
        # equality alone cannot share slots: two written aggregates can each call a volatile function.
        for index, aggregate in enumerate(agg for expr in original for agg in _aggregates(expr)):
            aggregate.meta[_AGGREGATE] = _Binding(index)
        names = _Names(tree, dialect, held)
        self.keys = names.group_keys()
        self.having = names.expand(having.this) if having is not None else None
        self.order = names.order_keys()
        needed = [*checked, *(key.this for key in self.order)]
        if self.having is not None:
            needed.append(self.having)
        self.early = {_slot(agg, _AGGREGATE): agg for expr in needed for agg in _aggregates(expr)}
        self.deferred = {_slot(agg, _AGGREGATE): agg for expr in self.values for agg in _aggregates(expr)
                         if _slot(agg, _AGGREGATE) not in self.early}
        self.people = [_people(ref) for ref in marked]
        self.minimums = [ref.rule.minimum for ref in marked]
        self.columns = {
            col: f"v{index}" for index, col in enumerate(dict.fromkeys(
                node for expression in [*self.values, *needed, *self.people]
                for node in _walk(expression) if isinstance(node, exp.Column)
            ))
        }

    def _stage(self, name: str) -> str:
        return f"{self.prefix}_{name}"

    def _input(self) -> exp.Select:
        # Moving the source tree here preserves the engine's FROM, JOIN and WHERE name binding.
        source = self.tree.copy()
        for name in ("with_", "group", "having", "order", "limit", "offset"):
            source.set(name, None)
        source.set("expressions", [
            *[_alias(column, label) for column, label in self.columns.items()],
            *[_alias(key, f"k{index}") for index, key in enumerate(self.keys)],
            _alias(exp.Window(this=exp.RowNumber()), "row_id"),
        ])
        return source

    def _map(self, value: exp.Expression, raw: str, computed: str | None = None) -> exp.Expression:
        def column(node: exp.Column) -> exp.Column:
            return _col(raw, self.columns[node])

        def replace(node: exp.Expression) -> exp.Expression | None:
            if computed is not None and groups._aggregate_value(node):
                slot = _slot(node, _AGGREGATE)
                return _col(computed if slot in self.early else self.late, _agg_name(slot))
            return column(node) if isinstance(node, exp.Column) else None

        return _map_local(value, replace, bind_outer=True)

    def _keys(self) -> list[exp.Column]:
        return [_col(self.input, f"k{index}") for index in range(len(self.keys))]

    def _members(self) -> exp.Select:
        # Use the database's grouping equality, not a join on the group keys. Equality joins can
        # disagree with grouping for composite keys and special values, such as floating-point NaN.
        group = exp.Window(this=exp.Min(this=_col(self.input, "row_id")), partition_by=self._keys())
        return exp.select(_star(self.input), _alias(group, "sample_id")).from_(self.input)

    def _stats(self) -> exp.Select:
        if self.dialect == "bigquery":
            # GoogleSQL cannot partition windows by every groupable type, including FLOAT64.
            source, keys = self.input, self._keys()
            row = _col(source, "row_id")
            identity = [_alias(exp.Min(this=row.copy()), "sample_id")]
            if keys:
                identity.append(_alias(exp.ArrayAgg(this=row), "members"))
        else:
            source = self.members
            group = _col(source, "sample_id")
            keys = [group] if self.keys else []
            identity = [group.copy()] if keys else [_alias(exp.Min(this=group), "sample_id")]
        query = exp.select(
            *identity,
            *[_alias(self._map(agg, source), _agg_name(slot)) for slot, agg in self.early.items()],
            *[_alias(self._map(agg, source), f"people{index}") for index, agg in enumerate(self.people)],
        ).from_(source)
        return query.group_by(*keys) if keys else query

    def _join_members(self, query: exp.Select, relation: str) -> tuple[exp.Select, str]:
        if self.dialect == "bigquery":
            if not self.keys:
                return query.join(self.input, on=exp.true()), self.input
            member = exp.Unnest(expressions=[_col(relation, "members")],
                                alias=exp.TableAlias(columns=[exp.to_identifier("member")]))
            query = query.join(member, join_type="CROSS")
            match = exp.EQ(this=_col(self.input, "row_id"), expression=exp.column("member"))
            return query.join(self.input, on=match), self.input
        match = exp.EQ(this=_col(self.members, "sample_id"), expression=_col(relation, "sample_id"))
        return query.join(self.members, on=match), self.members

    def _sample_join(self, query: exp.Select, relation: str) -> exp.Select:
        table = exp.alias_(exp.to_table(self.input), self.sample, table=True)
        match = exp.EQ(this=_col(relation, "sample_id"), expression=_col(self.sample, "row_id"))
        return query.join(table, on=match, join_type="LEFT")

    def _ready(self) -> exp.Select:
        query = exp.select(_star(self.stats)).from_(self.stats)
        if self.having is not None:
            query = self._sample_join(query, self.stats).where(self._map(self.having, self.sample, self.stats))
        return query

    def _outputs(self) -> exp.Select:
        # Keep CASE and COALESCE intact so the database selects their arms. The guard and the page
        # read these very values, not separate evaluations of the expressions that produced them.
        query, raw = self._join_members(exp.select().from_(self.ready), self.ready)
        return query.select(
            _col(self.ready, "sample_id"), _col(raw, "row_id"),
            *[_alias(self._map(value, raw, self.ready), _output_name(value)) for value in self.checked],
        )

    def _bad(self) -> exp.Select:
        checks = [groups._nonuniform(_col(self.outputs, _output_name(value)), self.dialect) for value in self.checked]
        group = _col(self.outputs, "sample_id")
        return exp.select(group).from_(self.outputs).group_by(group).having(exp.or_(*checks)).limit(1)

    def _has_bad_group(self) -> exp.Exists:
        return exp.Exists(this=exp.select("1").from_(self.bad))

    def _output_join(self, query: exp.Select, relation: str) -> exp.Select:
        match = exp.EQ(this=_col(relation, "sample_id"), expression=_col(self.outputs, "row_id"))
        return query.join(self.outputs, on=match, join_type="LEFT")

    def _page(self) -> exp.Select:
        source = exp.select(_star(self.ready)).from_(self.ready)
        if self.checked:
            source = source.where(exp.Not(this=self._has_bad_group()))
        keys = []
        if self.order:
            source = self._sample_join(source, self.ready)
            if self.checked:
                source = self._output_join(source, self.ready)
            for index, key in enumerate(self.order):
                name = f"sort{index}"
                source = source.select(_alias(self._output(key.this, self.sample, self.ready), name))
                ordered = key.copy()
                ordered.set("this", _col(self.sorted, name))
                keys.append(ordered)
        order = exp.Order(expressions=keys) if keys else None
        number = exp.Window(this=exp.RowNumber(), order=order)
        query = exp.select(_star(self.sorted), _alias(number, "page_row")).from_(source.subquery(self.sorted))
        limit = self.tree.args.get("limit")
        options = limit.args.get("limit_options") if limit is not None else None
        # A unique row number can order the reply, but cannot define a WITH TIES boundary.
        if options is not None and options.args.get("with_ties") and order is not None:
            query.set("order", order.copy())
        else:
            query = query.order_by(exp.Ordered(this=exp.column("page_row", quoted=True), nulls_first=True))
        for name in ("limit", "offset"):
            if (clause := self.tree.args.get(name)) is not None:
                query.set(name, clause.copy())
        return query

    def _enough(self) -> exp.Expression:
        return exp.and_(*[
            exp.GTE(this=_col(self.page, f"people{index}"), expression=exp.Literal.number(minimum))
            for index, minimum in enumerate(self.minimums)
        ])

    def _late(self) -> exp.Select:
        group = _col(self.page, "sample_id")
        query, source = self._join_members(exp.select().from_(self.page), self.page)
        return (query.select(group, *[_alias(self._map(agg, source), _agg_name(slot)) for slot, agg in self.deferred.items()])
                .where(self._enough()).group_by(group))

    def _output(self, value: exp.Expression, raw: str, computed: str) -> exp.Expression:
        if _binding(value, _OUTPUT) is not None:
            return _col(self.outputs, _output_name(value))
        return self._map(value, raw, computed)

    def _render(self, counts: tuple[groups.Count, ...]) -> exp.Select:
        # Small groups still need a count row for the gateway, but not their discarded projections.
        visible = [exp.Case(ifs=[exp.If(this=self._enough(), true=self._output(value, self.sample, self.page))])
                   for value in self.values]
        query = exp.select(
            *visible, _col(self.page, "page_row"),
            *[_alias(_col(self.page, f"people{index}"), count.name) for index, count in enumerate(counts)],
        ).from_(self.page)
        if self.checked:
            query = self._output_join(query, self.page)
        if self.deferred:
            match = exp.EQ(this=_col(self.page, "sample_id"), expression=_col(self.late, "sample_id"))
            query = query.join(self.late, on=match, join_type="LEFT")
        return query

    def statement(self, counts: tuple[groups.Count, ...]) -> exp.Query:
        with_ = self.tree.args.get("with_")
        ctes = [cte.copy() for cte in with_.expressions] if with_ is not None else []
        recursive = self.dialect in ("mysql", "bigquery")
        for name, query in [(self.input, self._input()),
                            *([(self.members, self._members())] if self.dialect != "bigquery" else []),
                            (self.stats, self._stats()), (self.ready, self._ready()),
                            *([(self.outputs, self._outputs()), (self.bad, self._bad())] if self.checked else []),
                            (self.page, self._page()),
                            *([(self.late, self._late())] if self.deferred else [])]:
            shared = name in (self.input, self.members, self.ready, self.outputs, self.page)
            if shared and recursive:
                # These engines need a recursive CTE to share the evaluated work. An empty
                # recursive term makes the working table exactly the result of its base term.
                base = exp.Subquery(this=query) if query.args.get("limit") is not None else query
                query = exp.Union(this=base, expression=exp.select("*").from_(name).where(exp.false()), distinct=False)
            cte = exp.CTE(this=query, alias=exp.TableAlias(this=exp.to_identifier(name)))
            if shared and not recursive:
                cte.set("materialized", True)
            ctes.append(cte)

        # The zero-row arm keeps native labels and types, including duplicate labels and unnamed
        # expressions, without re-reading the inputs. The last arm carries only the failed verdict.
        labels = self.tree.copy().limit(0)
        for name in ("with_", "order", "offset"):
            labels.set(name, None)
        labels.append("expressions", _alias(exp.Literal.number(0), self._stage("position")))
        for count in counts:
            labels.append("expressions", _alias(exp.Literal.number(0), count.name))
        statement = exp.Union(this=exp.Subquery(this=labels), expression=self._render(counts), distinct=False)
        if self.checked:
            sentinel = (exp.select(*[exp.Null() for _ in self.values], exp.Literal.number(0),
                                   exp.Literal.number(groups.NONUNIFORM_OUTPUT),
                                   *[exp.Literal.number(0) for _ in counts[1:]])
                        .where(self._has_bad_group()))
            statement = exp.Union(this=statement, expression=sentinel, distinct=False)
        statement.set("with_", exp.With(expressions=ctes, recursive=recursive or (with_ is not None and with_.args.get("recursive"))))
        statement.set("order", exp.Order(expressions=[exp.Ordered(this=exp.Literal.number(len(self.values) + 1), nulls_first=True)]))
        return statement


class _Names:
    def __init__(self, tree: exp.Select, dialect: str, held: frozenset[str] | None):
        self.tree, self.dialect, self.held = tree, dialect, held
        self.items = list(tree.expressions)
        self.aliases = {self.name(item.args["alias"]): item.this for item in self.items if isinstance(item, exp.Alias)}

    def name(self, identifier: exp.Identifier) -> str:
        return normalize(identifier, self.dialect) if self.dialect == "postgres" else ascii_lower(identifier.name)

    def _alias(self, node: exp.Expression, *, output_first: bool = False) -> exp.Expression | None:
        if not isinstance(node, exp.Column) or node.table or not isinstance(node.this, exp.Identifier):
            return None
        label = self.name(node.this)
        source = label if self.dialect == "postgres" else groups._fold(node.name)
        if output_first or (self.held is not None and source not in self.held):
            return self.aliases.get(label)
        return None

    def expand(self, node: exp.Expression) -> exp.Expression:
        return _map_local(node, self._alias)

    def _ordinal(self, node: exp.Expression) -> exp.Expression | None:
        if isinstance(node, exp.Literal) and node.is_int and 1 <= int(node.this) <= len(self.items):
            return self.items[int(node.this) - 1].unalias()
        return None

    def group_keys(self) -> list[exp.Expression]:
        group = self.tree.args.get("group")
        if group is None:
            return []
        if group.args.get("all"):
            return [item.unalias() for item in self.items if not groups._aggregates([item])]
        return [self._ordinal(key) or self.expand(key) for key in group.expressions]

    def order_keys(self) -> list[exp.Ordered]:
        result = []
        order = self.tree.args.get("order")
        for key in order.expressions if order is not None else ():
            ordered = key.copy()
            value = self._ordinal(key.this) or self._alias(key.this, output_first=True) or self.expand(key.this)
            ordered.set("this", value.copy())
            result.append(ordered)
        return result


def _mark_correlations(tree: exp.Select, dialect: str) -> None:
    source = tree
    originals = {}
    if dialect == "postgres":
        # The resolver returns headings as strings. Normalize identifiers while quotes still
        # distinguish them, without changing the original tree used to render the labels.
        source = tree.copy()
        originals = {id(copy): original for copy, original in zip(source.walk(), tree.walk(), strict=True)}
        for node in source.find_all(exp.Identifier):
            node.set("this", normalize(node, dialect))
    root = build_scope(source)
    if root is None:
        return
    schema = MappingSchema(dialect=dialect)

    def name(identifier: exp.Expression) -> str:
        return normalize(identifier, dialect) if isinstance(identifier, exp.Identifier) else ""

    @cache
    def labels(scope: Scope) -> frozenset[str]:
        # Catalog reads are already derived tables with explicit served columns. Expand a user
        # derived star from its inputs so a local name is not mistaken for a correlated column.
        resolver = Resolver(scope, schema)
        found = set()
        for alias, (_, source) in scope.selected_sources.items():
            columns = resolver.get_source_columns(alias)
            if "*" in columns and isinstance(source, Scope) and source.scope_type is not ScopeType.CTE:
                found.update(labels(source))
            else:
                found.update(columns or ["*"])
        return frozenset(found if dialect == "postgres" else map(ascii_lower, found))

    def local(scope: Scope, column: exp.Column) -> bool:
        qualifier = name(column.args.get("table"))
        if qualifier:
            for reference, relation in scope.references:
                alias = relation.args.get("alias")
                if alias is None and isinstance(relation.parent, (exp.Subquery, exp.Lateral)):
                    alias = relation.parent.args.get("alias")
                identifier = alias.this if alias is not None else relation.this
                if (name(identifier) or reference) == qualifier:
                    return True
            if dialect not in ("bigquery", "duckdb"):
                return False
        field = qualifier or name(column.this)
        return bool({field if dialect == "postgres" else ascii_lower(field), "*"} & labels(scope))

    scopes = {id(scope.expression): scope for scope in root.traverse() if isinstance(scope.expression, exp.Select)}
    owners = {}
    for scope in scopes.values():
        if scope is root or not scope.can_be_correlated:
            continue
        for column in scope.columns:
            if column.find_ancestor(exp.Select) is not scope.expression:
                continue
            owner = scope
            while owner is not root and owner.can_be_correlated and not local(owner, column):
                owner = owner.parent
            owners[id(column)] = owner
            if owner is root:
                originals.get(id(column), column).meta[_CORRELATED] = _Binding()

    if dialect != "postgres":
        return
    for aggregate in source.walk():
        if not groups._aggregate_value(aggregate) or (isinstance(aggregate.parent, exp.Filter) and aggregate.parent.this is aggregate):
            continue
        scope = scopes.get(id(aggregate.find_ancestor(exp.Select)))
        if scope is None or scope is root:
            continue
        ancestors = set()
        while scope is not None:
            ancestors.add(scope)
            scope = scope.parent
        # PostgreSQL assigns an aggregate to the nearest level referenced by its arguments or
        # FILTER. References local to a lower subquery do not determine the aggregate's level.
        referenced = {
            owners.get(id(column), scopes.get(id(column.find_ancestor(exp.Select))))
            for column in aggregate.find_all(exp.Column)
        }
        if referenced & ancestors == {root}:
            originals[id(aggregate)].meta[_OUTER_AGGREGATE] = _Binding()


def _belongs_to_outer_query(node: exp.Expression) -> bool:
    return _binding(node, _CORRELATED) is not None or _binding(node, _OUTER_AGGREGATE) is not None


def _walk(
    node: exp.Expression, *, stop: Callable[[exp.Expression], bool] = lambda _: False, nested: bool = False,
) -> Iterator[exp.Expression]:
    nested |= isinstance(node, exp.Query)
    if not nested or _belongs_to_outer_query(node):
        yield node
        if stop(node):
            return
    for child in node.iter_expressions():
        yield from _walk(child, stop=stop, nested=nested)


def _aggregates(node: exp.Expression) -> Iterator[exp.Expression]:
    return (child for child in _walk(node, stop=groups._aggregate_value) if groups._aggregate_value(child))


def _columns_outside_aggregates(node: exp.Expression) -> Iterator[exp.Column]:
    return (child for child in _walk(node, stop=groups._aggregate_value) if isinstance(child, exp.Column))


def _map_local(
    node: exp.Expression, change: Callable[[exp.Expression], exp.Expression | None], *, bind_outer: bool = False,
) -> exp.Expression:
    def apply(part: exp.Expression, nested: bool = False) -> exp.Expression:
        nested |= isinstance(part, exp.Query)
        if nested and not bind_outer:
            return part
        if not nested or _belongs_to_outer_query(part):
            if (replacement := change(part)) is not None:
                return replacement.copy()
        for child in list(part.iter_expressions()):
            replaced = apply(child, nested)
            if replaced is not child:
                child.replace(replaced)
        return part

    return apply(node.copy())


def _agg_name(slot: int) -> str:
    return f"aggregate{slot}"


def _output_name(node: exp.Expression) -> str:
    return f"output{_slot(node, _OUTPUT)}"


def _col(relation: str, name: str) -> exp.Column:
    return exp.column(name, table=relation, quoted=True)


def _star(relation: str) -> exp.Column:
    return exp.Column(this=exp.Star(), table=exp.to_identifier(relation))


def _alias(node: exp.Expression, name: str) -> exp.Expression:
    return exp.alias_(node.copy(), name, quoted=True)


def _people(ref: groups.Marked) -> exp.Count:
    person = exp.Column(this=exp.to_identifier(ref.person.name, quoted=True), table=ref.qualifier.copy())
    return exp.Count(this=exp.Distinct(expressions=[person]))
