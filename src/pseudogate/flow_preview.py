"""Compare one unsaved dbt SQL model with its manifest, without executing it."""

from __future__ import annotations

from dataclasses import replace

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import build_scope

from . import flow
from .flow_columns import _column_key
from .flow_sql import resolve_model_sql
from .labels import Label, dbt_docs

PREVIEW_VERSION = 1


def what_if(
    manifest: dict,
    model_id: str,
    sql: str,
    *,
    labels: list[Label] | None = None,
    ai_tags: tuple[str, ...] = flow.DEFAULT_AI_TAGS,
    masking_functions: frozenset[str] = frozenset(),
) -> dict:
    """Report columns and leaks changed by replacing one model's SQL in memory.

    Use a dbt unique id. Manifest labels always apply; pass config labels as extra.
    An unusable proposal raises FlowError before returning a report.
    """
    nodes = flow._nodes(manifest)
    model = nodes.get(model_id)
    if not model or model.resource_type != "model" or model.language != "sql":
        raise flow.FlowError("Choose a SQL model by its dbt unique id, such as model.shop_demo.ai_customer_contacts.")
    if model.sql is None:
        raise flow.FlowError("The model has no compiled SQL to compare. Run `dbt compile` and use its manifest.")
    dialect_name = flow._dialect(manifest)
    dialect = Dialect.get_or_raise(dialect_name)
    resolved = resolve_model_sql(manifest, sql)
    try:
        # SQLGlot also logs fallback commands, before we can refuse them.
        statements = [stmt for stmt in sqlglot.parse(resolved.sql, read=dialect, error_message_context=0)
                      if stmt is not None and not isinstance(stmt, exp.Semicolon)]
        if len(statements) != 1 or not isinstance(tree := statements[0], exp.Query):
            raise flow.FlowError("The proposed model must be a single SELECT query.")
        selects = list(tree.find_all(exp.Select))
        if not selects or not all(select.expressions for select in selects) or tree.find(exp.DML, exp.DDL, exp.Into):
            raise flow.FlowError("The proposed model must be a single SELECT query.")
        dependencies = _dependencies(tree, nodes, dialect_name)
        proposed_sql = tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except SqlglotError as error:
        reason = flow._unreadable(error).replace("its compiled SQL", "the resolved proposal")
        raise flow.FlowError(f"Proposed model: {reason}.") from None
    except RecursionError:
        raise flow.FlowError("Proposed model SQL is too deeply nested to follow.") from None
    _check_cycle(model_id, dependencies, nodes)
    # The old YAML headings must not resurrect projections the proposal removed.
    replacement = replace(model, sql=proposed_sql, raw_sql=sql, columns=[], depends_on=dependencies)
    proposed = {**nodes, model_id: replacement}
    all_labels = (labels or []) + dbt_docs(manifest).labels
    before = flow._follow(manifest, nodes, all_labels, ai_tags, masking_functions)
    after = flow._follow(manifest, proposed, all_labels, ai_tags, masking_functions, edited_model=model_id)
    if any(node.unique_id == model_id for node, _ in before.not_followed):
        raise flow.FlowError("Cannot follow the current model's compiled SQL. Check the manifest before previewing.")
    if any(node.unique_id == model_id for node, _ in after.not_followed):
        raise flow.FlowError("Cannot follow the proposed model's SQL. Check its relations and query shape.")
    old_graph, new_graph = flow.graph(before), flow.graph(after)
    old_columns, old_leaks = _snapshot(old_graph, dialect)
    new_columns, new_leaks = _snapshot(new_graph, dialect)
    old_expressions = _expressions(sqlglot.parse_one(model.sql, read=dialect), dialect)
    new_expressions = _expressions(tree, dialect)
    changed_expressions = {(model_id, key) for key in old_expressions.keys() & new_expressions.keys()
                           if old_expressions[key] != new_expressions[key]}
    return {
        "version": PREVIEW_VERSION,
        "model": model_id,
        "not_followed": {"before": old_graph["not_followed"], "after": new_graph["not_followed"]},
        "columns": {
            "added": [new_columns[key] for key in sorted(new_columns.keys() - old_columns.keys())],
            "removed": [old_columns[key] for key in sorted(old_columns.keys() - new_columns.keys())],
            "changed": [{"before": old_columns[key], "after": new_columns[key],
                         "expression_changed": key in changed_expressions}
                        for key in sorted(old_columns.keys() & new_columns.keys())
                        if old_columns[key] != new_columns[key] or key in changed_expressions],
        },
        "leaks": {
            "before": len(old_leaks),
            "after": len(new_leaks),
            "opened": [new_leaks[key] for key in sorted(new_leaks.keys() - old_leaks.keys())],
            "closed": [old_leaks[key] for key in sorted(old_leaks.keys() - new_leaks.keys())],
        },
    }


def _dependencies(tree: exp.Query, nodes: dict[str, flow.Node], dialect: str | None) -> list[str]:
    scope = build_scope(tree)
    if scope is None:
        raise flow.FlowError("The proposed model must be a single SELECT query.")
    paths = {key: flow._node_relation(node, dialect) for key, node in nodes.items()}
    used: dict[str, None] = {}
    for inner in scope.traverse():
        for _, source in inner.selected_sources.values():
            if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
                continue
            path = flow._relation_key(source, dialect)
            matches = [key for key, candidate in paths.items() if flow._matches_relation(path, candidate)]
            if not matches:
                raise flow.FlowError("A proposed relation is not in the manifest; use ref() or source() for a known node.")
            if len(matches) > 1:
                raise flow.FlowError("A proposed relation is ambiguous; qualify it or use ref() or source().")
            used[matches[0]] = None
    return list(used)


def _check_cycle(model_id: str, dependencies: list[str], nodes: dict[str, flow.Node]) -> None:
    pending = list(dependencies)
    visited = set()
    while pending:
        key = pending.pop()
        if key == model_id:
            raise flow.FlowError("The proposed SQL creates a circular dbt dependency.")
        if key in nodes and key not in visited:
            visited.add(key)
            pending.extend(nodes[key].depends_on)


def _expressions(tree: exp.Expr, dialect: Dialect) -> dict[str, exp.Expr]:
    if not isinstance(tree, exp.Select):
        return {}
    return {_column_key(dialect, projection.output_name): normalize_identifiers(projection.unalias().copy(), dialect=dialect)
            for projection in tree.selects
            if projection.output_name and not projection.is_star and isinstance(projection.unnest(), (exp.Alias, exp.Column))}


def _snapshot(graph: dict, dialect: Dialect) -> tuple[dict, dict]:
    columns = {}
    leaks = {}
    for node in graph["nodes"]:
        model_id = node["id"]
        personal: dict[str, list[dict]] = {}
        for entry in node["personal_columns"]:
            key = _column_key(dialect, entry["column"])
            personal.setdefault(key, []).append(entry)
            if entry["leak"]:
                origin = entry["from"]
                leaks[model_id, key, origin["node"], origin["column"]] = {"node": model_id, **entry}
        for entry in graph["columns"][model_id]:
            key = _column_key(dialect, entry["column"])
            origins = sorted(personal.get(key, []), key=lambda origin: (origin["from"]["node"], origin["from"]["column"]))
            columns[model_id, key] = {"node": model_id, **entry, "personal": origins}
    return columns, leaks
