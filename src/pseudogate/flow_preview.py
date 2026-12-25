"""Compare one unsaved dbt SQL model with its manifest, without executing it."""

from __future__ import annotations

from dataclasses import dataclass, replace

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError

from . import flow
from .flow_columns import (
    RelationPath, _CallBinding, _PreviewColumns, _column_key, _relation_key, _relation_matches, direct_columns,
)
from .flow_sql import _resolve_model_sql, relation_sql
from .labels import Label, dbt_docs

PREVIEW_VERSION = 1
ColumnKey = tuple[str, str]
LeakKey = tuple[str, str, str, str]


@dataclass
class _Snapshot:
    columns: dict[ColumnKey, dict]
    leaks: dict[LeakKey, dict]
    count: int | None
    warnings: list[dict]
    unknown_shapes: set[str]
    unknown_inputs: set[ColumnKey]

    def unresolved(self, key: ColumnKey) -> bool:
        return key in self.unknown_inputs or (key not in self.columns and key[0] in self.unknown_shapes)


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
    resolved, occurrences = _resolve_model_sql(manifest, sql, model_id)
    paths = _manifest_paths(manifest, nodes, dialect_name)
    try:
        # SQLGlot also logs fallback commands, before we can refuse them.
        statements = [stmt for stmt in sqlglot.parse(resolved.sql, read=dialect, error_message_context=0)
                      if stmt is not None and not isinstance(stmt, exp.Semicolon)]
        if len(statements) != 1 or not isinstance(tree := statements[0], exp.Query):
            raise flow.FlowError("The proposed model must be a single SELECT query.")
        selects = list(tree.find_all(exp.Select))
        if not selects or not all(select.expressions for select in selects) or tree.find(exp.DML, exp.DDL, exp.Into):
            raise flow.FlowError("The proposed model must be a single SELECT query.")
        dependencies = _dependencies(tree, paths, occurrences, dialect_name)
    except SqlglotError as error:
        reason = flow._unreadable(error).replace("its compiled SQL", "the resolved proposal")
        raise flow.FlowError(f"Proposed model: {reason}.") from None
    except RecursionError:
        raise flow.FlowError("Proposed model SQL is too deeply nested to follow.") from None
    _check_cycle(model_id, dependencies, nodes)
    proposed = {**nodes, model_id: replace(model, sql=resolved.sql, raw_sql=sql,
                                          depends_on=dependencies, preview_query=tree)}
    all_labels = (labels or []) + dbt_docs(manifest).labels
    signatures: dict[tuple, int] = {}
    refresh = {model_id}
    for node in flow._order(proposed):
        if refresh.intersection(node.depends_on):
            refresh.add(node.unique_id)
    old_scan = _PreviewColumns(paths, refresh, model_id, signatures)
    new_scan = _PreviewColumns(paths, refresh, model_id, signatures)
    old = _snapshot(manifest, nodes, old_scan, all_labels, ai_tags, masking_functions, dialect)
    new = _snapshot(manifest, proposed, new_scan, all_labels, ai_tags, masking_functions, dialect)
    expressions = {(model_id, key) for key in old_scan.definitions.keys() & new_scan.definitions.keys()
                   if old_scan.definitions[key] != new_scan.definitions[key]}
    return {
        "version": PREVIEW_VERSION,
        "model": model_id,
        "not_followed": {"before": old.warnings, "after": new.warnings},
        "columns": {
            "added": [new.columns[key] for key in sorted(new.columns.keys() - old.columns.keys())
                      if key[0] not in old.unknown_shapes],
            "removed": [old.columns[key] for key in sorted(old.columns.keys() - new.columns.keys())
                        if key[0] not in new.unknown_shapes],
            "changed": [{"before": old.columns[key], "after": new.columns[key],
                         "expression_changed": key in expressions}
                        for key in sorted(old.columns.keys() & new.columns.keys())
                        if old.columns[key] != new.columns[key] or key in expressions],
        },
        "leaks": _leak_delta(old, new),
    }


def _manifest_paths(manifest: dict, nodes: dict[str, flow.Node], dialect: str | None) -> dict[str, RelationPath]:
    items = {**(manifest.get("sources") or {}), **(manifest.get("nodes") or {})}
    try:
        return {key: _relation_key(sqlglot.parse_one(relation_sql(items[key], dialect), into=exp.Table, read=dialect,
                                                    error_message_context=0), dialect) for key in nodes}
    except SqlglotError:
        raise flow.FlowError("A relation name in the dbt manifest could not be read. Use a current compiled manifest.") from None


def _dependencies(tree: exp.Query, paths: dict[str, RelationPath], occurrences: dict[int, str],
                  dialect: str | None) -> list[str]:
    used: dict[str, None] = {}
    for table in flow._physical_tables(tree, dialect):
        path = _relation_key(table, dialect)
        end = table.this.meta.get("end")
        called = occurrences.get(end) if type(end) is int else None
        if called is not None and called in paths and paths[called] == path:
            table.meta["flow_dbt_id"] = _CallBinding(called)
            used[called] = None
            continue
        matches = [key for key, candidate in paths.items() if _relation_matches(path, candidate)]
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


def _snapshot(manifest: dict, nodes: dict[str, flow.Node], scan: _PreviewColumns, labels: list[Label],
              ai_tags: tuple[str, ...], masking: frozenset[str], dialect: Dialect) -> _Snapshot:
    columns = direct_columns(flow._order(nodes), flow._dialect(manifest), preview=scan)
    refreshed = {key: replace(node, columns=[item["column"] for item in columns[key]]) if key in scan.refresh else node
                 for key, node in nodes.items()}
    lineage = flow._follow(manifest, refreshed, labels, ai_tags, masking, relation_paths=scan.paths)
    warnings = [{"node": node.unique_id, "reason": reason} for node, reason in lineage.not_followed]
    failed = {item["node"] for item in warnings}
    unknown_shapes = failed | scan.unknown_shapes
    unknown_inputs: set[ColumnKey] = set()
    by_column: dict[ColumnKey, dict] = {}
    leaks: dict[LeakKey, dict] = {}
    for node in lineage.nodes:
        node_id = node.unique_id
        if node_id in scan.unknown_shapes and node_id not in failed:
            warnings.append({"node": node_id, "reason": "output column names could not all be followed"})
        personal: dict[str, list[dict]] = {}
        for entry in flow._personal_columns(lineage, node_id):
            key = _column_key(dialect, entry["column"])
            personal.setdefault(key, []).append(entry)
            if entry["leak"]:
                origin = entry["from"]
                leaks[node_id, key, origin["node"], origin["column"]] = {"node": node_id, **entry}
        for entry in columns[node_id]:
            name = entry["column"]
            key = _column_key(dialect, name)
            inputs = entry["from"]
            if node_id in failed or inputs is None or any(
                (item["node"], _column_key(dialect, item["column"])) in unknown_inputs for item in inputs
            ):
                unknown_inputs.add((node_id, key))
                if node_id not in failed:
                    warnings.append({"node": node_id, "column": name, "reason": "column inputs could not be fully followed"})
            origins = sorted(personal.get(key, []), key=lambda origin: (origin["from"]["node"], origin["from"]["column"]))
            by_column[node_id, key] = {"node": node_id, **entry, "personal": origins}
    incomplete = unknown_shapes | {node for node, _ in unknown_inputs}
    count = None if incomplete.intersection(lineage.ai) else len(leaks)
    return _Snapshot(by_column, leaks, count, warnings, unknown_shapes, unknown_inputs)


def _leak_delta(old: _Snapshot, new: _Snapshot) -> dict:
    opened, closed, uncertain = [], [], []
    for key in sorted(old.leaks.keys() ^ new.leaks.keys()):
        if old.unresolved(key[:2]) or new.unresolved(key[:2]):
            uncertain.append({"before": old.leaks.get(key), "after": new.leaks.get(key)})
        elif key in old.leaks:
            closed.append(old.leaks[key])
        else:
            opened.append(new.leaks[key])
    return {"before": old.count, "after": new.count, "opened": opened, "closed": closed, "uncertain": uncertain}
