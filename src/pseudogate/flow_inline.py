"""Conservative source-only expansion of flat DuckDB dbt models."""

from collections import Counter

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError, OptimizeError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from .flow import FlowError
from .flow_sql import relation_sql, resolve_model_dependencies

_DIALECT = "duckdb"
_MAX_EXPANSIONS = 128
_SAFE = {exp.Select, exp.From, exp.Join, exp.Table, exp.TableAlias, exp.Identifier,
         exp.Column, exp.Alias, exp.Group, exp.Literal, exp.EQ, exp.Count, exp.Min,
         exp.Sum, exp.SHA2, exp.Upper, exp.Star, exp.Distinct}


def _check(condition: bool) -> None:
    if not condition:
        raise FlowError("The model uses unsupported or inconsistent SQL for source expansion.")


def _active(node, allowed):
    return {key for key, value in node.args.items() if value not in (None, False, []) and key not in allowed}


def _name(identifier):
    _check(isinstance(identifier, exp.Identifier))
    return Dialect.get_or_raise(_DIALECT).normalize_identifier(identifier.copy()).name


def _scopes(tree):
    return traverse_scope(normalize_identifiers(tree.copy(), dialect=_DIALECT))


def _path(table):
    return tuple((part.name, bool(part.quoted)) for part in table.parts)


def _outputs(query):
    names = []
    for projection in query.expressions:
        if isinstance(projection, exp.Alias):
            names.append(_name(projection.args.get("alias")))
        elif isinstance(projection, exp.Column):
            names.append(_name(projection.this))
        else:
            _check(False)
    _check(len(names) == len(set(names)))
    return tuple(names)


def _sites(tree, bindings, items):
    scopes = _scopes(tree)
    _check(isinstance(tree, exp.Select) and len(scopes) == 1)
    actual = {}
    for reference, source in scopes[0].selected_sources.values():
        _check(isinstance(reference, exp.Table) and isinstance(source, exp.Table))
        end = reference.this.meta.get("end")
        _check(type(end) is int and end in bindings and end not in actual)
        actual[end] = bindings[end]
    _check(actual == bindings)
    sites = {}
    for table in tree.find_all(exp.Table):
        end = table.this.meta.get("end")
        _check(end in actual and end not in sites and actual[end] in items)
        expected = sqlglot.parse_one(relation_sql(items[actual[end]], _DIALECT), read=_DIALECT, into=exp.Table, error_message_context=0)
        _check(_path(table) == _path(expected))
        sites[end] = table
    _check(set(sites) == set(bindings))
    return sites


def _verify(tree, sites, bindings, sources, children):
    _check(not _active(tree, {"expressions", "from_", "joins", "group"}))
    _check(all(type(node) in _SAFE for node in tree.walk()))
    inputs = {}
    for end, table in sites.items():
        _check(not _active(table, {"this", "db", "catalog", "alias"}))
        _check((isinstance(table.parent, exp.From) and table.parent.this is table)
               or (isinstance(table.parent, exp.Join) and table.parent.this is table))
        alias = table.args.get("alias")
        _check(alias is None or not alias.args.get("columns"))
        name = _name(alias.this if alias else table.this)
        _check(name not in inputs)
        key = bindings[end]
        if key in sources:
            _check(table.args.get("db") is not None)
            columns = sources[key].get("columns")
            _check(isinstance(columns, dict) and bool(columns))
            declared = [_name(exp.to_identifier(column["name"])) for column in columns.values()]
            _check(len(declared) == len(set(declared)))
            inputs[name] = set(declared)
        else:
            _check(key in children)
            inputs[name] = set(_outputs(children[key]))
    _check(bool(inputs))
    for join in tree.args.get("joins", []):
        _check(not _active(join, {"this", "side", "on"}) and join.side in ("", "LEFT")
               and isinstance(join.args.get("on"), exp.EQ))
    group = tree.args.get("group")
    if group:
        _check(not _active(group, {"expressions"}) and all(
            isinstance(item, exp.Literal) and item.is_int and 1 <= int(item.this) <= len(tree.expressions)
            for item in group.expressions))
    for distinct in tree.find_all(exp.Distinct):
        _check(isinstance(distinct.parent, exp.Count) and distinct.parent.this is distinct
               and len(distinct.expressions) == 1 and isinstance(distinct.expressions[0], exp.Column)
               and not _active(distinct, {"expressions"}))
    for star in tree.find_all(exp.Star):
        _check(isinstance(star.parent, exp.Count) and star.parent.this is star and not _active(star, set()))
    for column in tree.find_all(exp.Column):
        _check(not _active(column, {"this", "table"}))
        owner = column.args.get("table")
        if owner is None:
            _check(len(inputs) == 1)
            local = next(iter(inputs.values()))
        else:
            _check(_name(owner) in inputs)
            local = inputs[_name(owner)]
        _check(_name(column.this) in local)
    return _outputs(tree)


def inline_model_sources(manifest: dict, model_id: str) -> str:
    """Return source-only SQL for the supported flat DuckDB subset, or raise FlowError.

    This static transformation is not an execution safety or authorization check.
    """
    try:
        _check((manifest.get("metadata") or {}).get("adapter_type") == _DIALECT)
        graph = resolve_model_dependencies(manifest, model_id)
        sources = manifest.get("sources") or {}
        items = {**(manifest.get("nodes") or {}), **sources}
        children, leaves, sizes = {}, {}, {}
        for key, (resolved, bindings) in graph.items():
            tree = sqlglot.parse_one(resolved.sql, read=_DIALECT, error_message_context=0)
            sites = _sites(tree, bindings, items)
            outputs = _verify(tree, sites, bindings, sources, children)
            expected_leaves = Counter()
            size = 0
            for end, table in sites.items():
                dependency = bindings[end]
                if dependency in sources:
                    expected_leaves[_path(table)] += 1
                else:
                    size += 1 + sizes[dependency]
                    _check(size <= _MAX_EXPANSIONS)
                    expected_leaves.update(leaves[dependency])
            aliases = tuple(_scopes(tree)[-1].selected_sources)
            local_columns = tuple(column.sql(dialect=_DIALECT) for column in tree.find_all(exp.Column))
            for end, table in sites.items():
                dependency = bindings[end]
                if dependency not in children:
                    continue
                alias = table.args.get("alias")
                table.replace(exp.Subquery(this=children[dependency].copy(), alias=(
                    alias.copy() if alias else exp.TableAlias(this=table.this.copy()))))
            rendered = tree.sql(dialect=_DIALECT, unsupported_level=sqlglot.ErrorLevel.RAISE)
            reparsed = sqlglot.parse_one(rendered, read=_DIALECT, error_message_context=0)
            _check(reparsed == tree and _outputs(reparsed) == outputs)
            _check(tuple(_scopes(reparsed)[-1].selected_sources) == aliases)
            _check(tuple(column.sql(dialect=_DIALECT) for column in reparsed.find_all(exp.Column)
                         if column.find_ancestor(exp.Select) is reparsed) == local_columns)
            _check(Counter(_path(table) for table in reparsed.find_all(exp.Table)) == expected_leaves)
            children[key], leaves[key], sizes[key] = reparsed, expected_leaves, size
        return children[model_id].sql(dialect=_DIALECT, unsupported_level=sqlglot.ErrorLevel.RAISE)
    except FlowError:
        raise
    except (SqlglotError, OptimizeError, RecursionError, KeyError, TypeError, ValueError, AttributeError):
        raise FlowError("The model could not be safely expanded to sources.") from None
