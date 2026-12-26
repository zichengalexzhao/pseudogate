"""Which columns are personal, and what kind of token each gets.

Labels come from three places: the ``personal`` map in pseudogate.yaml, dbt column
meta in a manifest.json, and BigQuery policy tags (read by the BigQuery backend).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .catalog import Table, ascii_lower
from .tokens import check_kind

GENERIC_KIND = "PII"


@dataclass(frozen=True)
class Label:
    """``table`` is ``*`` for any table; ``schema`` is empty for any schema."""

    schema: str
    table: str
    column: str
    kind: str
    source: str = "config"  # where the label was read: "config" or "dbt"

    def matches(self, table: Table, column: str) -> bool:
        if ascii_lower(self.column) != ascii_lower(column):
            return False
        if self.table != "*" and ascii_lower(self.table) != ascii_lower(table.name):
            return False
        return not self.schema or ascii_lower(self.schema) == ascii_lower(table.schema)

    @property
    def specificity(self) -> int:
        return (self.table != "*") + bool(self.schema)


def labels_from_config(personal: dict[str, str], section: str = "personal", check=check_kind) -> list[Label]:
    """Read ``column: KIND`` entries keyed ``table.column``, ``schema.table.column`` or ``*.column``.

    ``check`` reads each value, as a token kind for ``personal:`` or a part for ``parts:``."""
    labels = []
    for key, kind in personal.items():
        parts = str(key).split(".")
        if len(parts) == 2:
            schema, table, column = "", parts[0], parts[1]
        elif len(parts) == 3:
            schema, table, column = parts
        else:
            raise ValueError(
                f"{section} entry {key!r} must look like table.column, schema.table.column or *.column"
            )
        labels.append(Label(schema, table, column, check(kind)))
    return labels


def table_name(node: dict) -> str | None:
    """The name a dbt node has in the database: identifier (sources), alias or name."""
    return node.get("identifier") or node.get("alias") or node.get("name")


def _dbt_kind(meta: dict) -> str | None:
    value = meta.get("pii")
    if value is True:
        return GENERIC_KIND
    if isinstance(value, str) and value.strip():
        return check_kind(value)
    return None


@dataclass
class DbtDocs:
    labels: list[Label]
    table_descriptions: dict[str, str]  # by table name
    column_descriptions: dict[tuple[str, str], str]  # by table and column name


def read_dbt_manifest(path: str | Path) -> DbtDocs:
    """Labels and descriptions from models, seeds, snapshots and sources in a dbt manifest.

    A column is personal when its meta has ``pii: true`` (kind PII) or ``pii: EMAIL``
    (that kind). dbt 1.10 and later keep column meta under ``config.meta`` as well.
    Labels match the table name in any schema, because a manifest built for one target
    (a dev schema) must still label the same table in another.
    """
    return dbt_docs(json.loads(Path(path).read_text(encoding="utf-8")))


def dbt_docs(manifest: dict) -> DbtDocs:
    """Labels and descriptions from a manifest already in memory."""
    nodes = list(manifest.get("nodes", {}).values()) + list(manifest.get("sources", {}).values())
    labels: list[Label] = []
    tables: dict[str, str] = {}
    columns: dict[tuple[str, str], str] = {}
    for node in nodes:
        if node.get("resource_type") not in ("model", "seed", "snapshot", "source"):
            continue
        name = table_name(node)
        if not name:
            continue
        if node.get("description"):
            tables[ascii_lower(name)] = node["description"]
        for key, column in (node.get("columns") or {}).items():
            column_name = column.get("name") or key
            meta = {**(column.get("meta") or {}), **((column.get("config") or {}).get("meta") or {})}
            kind = _dbt_kind(meta)
            if kind:
                labels.append(Label("", name, column_name, kind, "dbt"))
            if column.get("description"):
                columns[(ascii_lower(name), ascii_lower(column_name))] = column["description"]
    return DbtDocs(labels, tables, columns)


def apply_labels(tables: list[Table], labels: list[Label], docs: DbtDocs | None = None) -> None:
    """Set each column's kind from the most specific matching label, and add dbt descriptions.

    Labels only add: a column a BigQuery policy tag already marked stays personal when
    no label matches it.
    """
    for table in tables:
        name = ascii_lower(table.name)
        if docs and not table.description:
            table.description = docs.table_descriptions.get(name, "")
        for column in table.columns:
            matching = [label for label in labels if label.matches(table, column.name)]
            if matching:
                chosen = max(matching, key=lambda label: label.specificity)
                column.kind, column.labelled = chosen.kind, chosen.source
            if docs and not column.description:
                column.description = docs.column_descriptions.get((name, ascii_lower(column.name)), "")
