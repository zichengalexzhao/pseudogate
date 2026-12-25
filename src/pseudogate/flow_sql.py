"""Resolve static dbt relation calls without compiling a project or running Jinja."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp

from .flow import FlowError, _dialect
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


def resolve_model_sql(manifest: dict, sql: str) -> ResolvedSQL:
    """Replace static ref()/source() calls with manifest relations, returning the referenced ids."""
    parts: list[str] = []
    dependencies: dict[str, None] = {}
    dialect = _dialect(manifest)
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
        unique_id, item = _lookup(manifest, name, args)
        relation = item.get("relation_name")
        if not relation:
            # Older manifests may omit relation_name; the components still belong to the same dbt node.
            relation = ".".join(exp.to_identifier(part, quoted=True).sql(dialect=dialect)
                                for part in (item.get("database"), item.get("schema"), table_name(item)) if part)
        text = sql[cursor:opening.start()]
        parts.extend((text.rstrip() if marker == "{{-" else text, relation))
        dependencies[unique_id] = None
        cursor = close
    return ResolvedSQL("".join((*parts, sql[cursor:])), tuple(dependencies))


def _lookup(manifest: dict, call: str, args: str) -> tuple[str, dict]:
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
    if len(candidates) > 1:
        raise FlowError(f"Jinja {call}() is ambiguous in the manifest; use an unambiguous dbt name.")
    return candidates[0]
