"""Resolve static dbt relation calls without compiling a project or running Jinja."""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .flow import FlowError, _dialect, _physical_tables
from .labels import table_name

_OPEN = re.compile(r"{{-|{{|{%|{#")
_NAME = r"(?:'[^'\\]*'|\"[^\"\\]*\")"
_REF = re.compile(rf"(?:(?P<package>{_NAME})\s*,\s*)?(?P<name>{_NAME})(?:\s*,\s*(?:version|v)\s*=\s*(?P<version>{_NAME}|\d+))?")
_SOURCE = re.compile(rf"(?P<source>{_NAME})\s*,\s*(?P<name>{_NAME})")
_CALL = re.compile(r"(ref|source)\s*\(\s*(.*?)\s*\)", re.DOTALL)
_JINJA_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


@dataclass(frozen=True)
class ResolvedSQL:
    sql: str
    dependencies: tuple[str, ...]


def resolve_model_sql(manifest: dict, sql: str, *, model_id: str | None = None) -> ResolvedSQL:
    """Replace static calls with manifest relations, preferring dbt's root then calling package."""
    return _resolve_model_sql(manifest, sql, model_id)[0]


def _resolve_model_sql(manifest: dict, sql: str, model_id: str | None,
                       starts: dict[int, int] | None = None) -> tuple[ResolvedSQL, dict[int, str]]:
    parts: list[str] = []
    dependencies: dict[str, None] = {}
    occurrences: dict[int, str] = {}
    length = 0
    dialect = _dialect(manifest)
    root = (manifest.get("metadata") or {}).get("project_name")
    caller = ((manifest.get("nodes") or {}).get(model_id) or {}).get("package_name")
    packages = tuple(dict.fromkeys(package for package in (root, caller) if package))
    cursor = 0
    while opening := _OPEN.search(sql, cursor):
        marker = opening[0]
        if not marker.startswith("{{"):
            name = _JINJA_NAME.match(sql[opening.end():].lstrip("- \t\r\n"))
            what = "comment" if marker == "{#" else name[0] if marker == "{%" and name else "delimiter"
            raise FlowError(f"Unsupported Jinja {what}; only static ref() and source() calls are allowed.")
        ending = sql.find("}}", opening.end())
        if ending == -1:
            raise FlowError("Unclosed Jinja expression; expected }} after ref() or source().")
        close = ending + 2
        if sql[ending - 1] == "-":
            ending -= 1
            while close < len(sql) and sql[close].isspace():
                close += 1
        body = sql[opening.end():ending].strip()
        call = _CALL.fullmatch(body)
        if not call:
            name = _JINJA_NAME.match(body)
            what = name[0] if name else "expression"
            raise FlowError(f"Unsupported Jinja {what}; only static ref() and source() calls are allowed.")
        name, args = call.groups()
        unique_id, item = _lookup(manifest, name, args, packages)
        relation = relation_sql(item, dialect).strip()
        text = sql[cursor:opening.start()]
        if marker == "{{-":
            text = text.rstrip()
        parts.extend((text, relation))
        length += len(text) + len(relation)
        # SQLGlot's final table identifier ends at this offset in the rendered SQL.
        occurrences[length - 1] = unique_id
        if starts is not None:
            starts[length - 1] = length - len(relation)
        dependencies[unique_id] = None
        cursor = close
    return ResolvedSQL("".join((*parts, sql[cursor:])), tuple(dependencies)), occurrences


def _validate_manifest(manifest: dict) -> None:
    if not isinstance(manifest, dict):
        raise FlowError("The dbt manifest is not valid for model resolution.")
    for field in ("metadata", "nodes", "sources"):
        value = manifest.get(field)
        if value is not None and not isinstance(value, dict):
            raise FlowError("The dbt manifest is not valid for model resolution.")
        if field != "metadata" and value is not None and any(
            not isinstance(key, str) or not isinstance(item, dict) for key, item in value.items()
        ):
            raise FlowError("The dbt manifest is not valid for model resolution.")


def resolve_bound_model_sql(
    manifest: dict, sql: str, *, model_id: str | None = None
) -> tuple[ResolvedSQL, dict[int, str]]:
    """Return resolved SQL and inclusive identifier-end offsets mapped to dbt IDs.

    Refuse SQL unless every physical relation is an exact static dbt call and every
    call occupies a physical relation position. This function opens no database.
    """
    _validate_manifest(manifest)
    return _bind_model_sql(manifest, sql, model_id)


def _bind_model_sql(manifest: dict, sql: str, model_id: str | None) -> tuple[ResolvedSQL, dict[int, str]]:
    try:
        starts: dict[int, int] = {}
        resolved, occurrences = _resolve_model_sql(manifest, sql, model_id, starts)
        dialect = _dialect(manifest)
        statements = [statement for statement in sqlglot.parse(resolved.sql, read=dialect, error_message_context=0)
                      if statement is not None]
        if len(statements) != 1 or not isinstance(statements[0], exp.Query):
            raise FlowError("The model must be a single query with bound dbt relations.")
        if any(not isinstance(table.this, exp.Identifier) for table in statements[0].find_all(exp.Table)):
            raise FlowError("A model relation is not bound to a dbt ref() or source() call.")
        if any(scope.udtfs for scope in traverse_scope(statements[0])):
            raise FlowError("A model relation is not bound to a dbt ref() or source() call.")
        bound: dict[int, str] = {}
        for table in _physical_tables(statements[0], dialect):
            end = table.this.meta.get("end")
            if type(end) is not int or end not in occurrences or end in bound:
                raise FlowError("A model relation is not bound to a dbt ref() or source() call.")
            if not table.parts or table.parts[0].meta.get("start") != starts[end]:
                raise FlowError("A model relation is not bound to a dbt ref() or source() call.")
            bound[end] = occurrences[end]
        if bound != occurrences:
            raise FlowError("A dbt ref() or source() call is not a physical table relation.")
        return resolved, bound
    except (SqlglotError, OptimizeError, RecursionError, AttributeError, KeyError, TypeError, ValueError):
        raise FlowError("The model SQL could not be read for dbt relation binding.") from None


def relation_sql(item: dict, dialect: str | None) -> str:
    # Older manifests may omit relation_name; the components still belong to the same dbt node.
    return item.get("relation_name") or ".".join(
        exp.to_identifier(part, quoted=True).sql(dialect=dialect)
        for part in (item.get("database"), item.get("schema"), table_name(item)) if part
    )


def _lookup(manifest: dict, call: str, args: str, packages: tuple[str, ...]) -> tuple[str, dict]:
    match = (_REF if call == "ref" else _SOURCE).fullmatch(args)
    if not match:
        raise FlowError(f"Unsupported arguments to Jinja {call}(); use literal dbt names.")
    values = {key: value[1:-1] if value[0] in "'\"" else value
              for key, value in match.groupdict().items() if value is not None}
    if call == "source":
        candidates = [(key, item) for key, item in (manifest.get("sources") or {}).items()
                      if item.get("source_name") == values["source"] and item.get("name") == values["name"]]
    else:
        candidates = [(key, item) for key, item in (manifest.get("nodes") or {}).items()
                      if item.get("resource_type") in ("model", "seed", "snapshot")
                      and item.get("name") == values["name"]
                      and ("package" not in values or item.get("package_name") == values["package"])
                      and (str(item.get("version")) == values["version"] if "version" in values
                           else item.get("version") == item.get("latest_version"))]
    if not candidates:
        raise FlowError(f"Jinja {call}() did not match a relation in the manifest.")
    if "package" not in values:
        for package in packages:
            preferred = [(key, item) for key, item in candidates if item.get("package_name") == package]
            if preferred:
                candidates = preferred
                break
    if len(candidates) > 1:
        raise FlowError(f"Jinja {call}() is ambiguous in the manifest; use an unambiguous dbt name.")
    return candidates[0]


def resolve_model_dependencies(manifest: dict, model_id: str) -> dict[str, tuple[ResolvedSQL, dict[int, str]]]:
    """Resolve a model graph without substituting relations or opening a database.

    Each returned binding belongs to the corresponding unmodified resolved SQL.
    Sources terminate traversal; other non-model dependencies are refused.
    """
    _validate_manifest(manifest)
    nodes = manifest.get("nodes") or {}
    sources = manifest.get("sources") or {}
    resolved_models: dict[str, tuple[ResolvedSQL, dict[int, str]]] = {}
    active: set[str] = set()

    def visit(unique_id: str) -> None:
        if unique_id in active:
            raise FlowError("The dbt model graph has a circular dependency.")
        if unique_id in resolved_models:
            return
        if len(active) >= 24 or len(resolved_models) + len(active) >= 128:
            raise FlowError("The dbt model graph exceeds the expansion limits.")
        item = nodes.get(unique_id)
        if not isinstance(item, dict) or item.get("resource_type") != "model":
            raise FlowError("A dbt dependency is missing or is not a SQL model.")
        if item.get("language", "sql") != "sql":
            raise FlowError("A dbt dependency is not a SQL model.")
        sql = item.get("raw_code") or item.get("raw_sql")
        if not isinstance(sql, str) or not sql.strip():
            raise FlowError("A dbt model has no raw SQL to resolve.")
        active.add(unique_id)
        result, bindings = _bind_model_sql(manifest, sql, unique_id)
        for dependency in result.dependencies:
            if dependency in sources:
                if dependency in nodes:
                    raise FlowError("A dbt dependency has inconsistent manifest bindings.")
            else:
                visit(dependency)
        active.remove(unique_id)
        resolved_models[unique_id] = (result, bindings)

    visit(model_id)
    return resolved_models
