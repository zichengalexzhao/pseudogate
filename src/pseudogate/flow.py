"""Follow personal columns through a dbt project and find the ones that reach an AI-facing table.

A column is personal when a label says so: ``pii`` in dbt column meta or an entry in
pseudogate.yaml (the same labels the gateway tokenizes). This module traces each one
through the compiled SQL of every model, column by column, and reports where it
arrives unmasked in a table an AI agent reads. A table is AI-facing when the model
carries an AI tag (``ai`` by default) or ``meta.ai_facing: true``, or when an exposure
with such a tag or flag depends on it.

What clears a label: ``COUNT`` and a comparison or ``IS NULL`` test, because none of
them returns the value. A hash or masking function (``sha256``, ``md5``, ``hash``, ...)
masks it: the column still carries the label, marked masked, which the graph shows and
the check does not report. Everything else carries it unmasked, including ``MIN``,
``MAX``, ``SUM``, ``COALESCE`` and string functions: ``min(email)`` returns an email.

dbt Core's manifest lists the tables each node reads, not the columns, so the column
paths here come from reading each model's compiled SQL.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.schema import MappingSchema

from .catalog import Table, ascii_lower
from .flow_columns import RelationPath, _bound_relation, _column_key, _set_names, direct_columns
from .labels import Label, table_name
from .rewrite import COMPARISONS, _is_cte_reference

DEFAULT_AI_TAGS = ("ai",)
GRAPH_VERSION = 1

# Recognised functions that return a count or a truth value, never the input.
CLEARING_NODES = (exp.Count, exp.ApproxDistinct, exp.Is, exp.Exists, *COMPARISONS)
CLEARING_FUNCTIONS = frozenset({"count_if", "countif"})  # read as Anonymous in some dialects
# Recognised functions that return a digest of the input.
MASKING_NODES = (exp.MD5, exp.MD5Digest, exp.SHA, exp.SHA1Digest, exp.SHA2, exp.SHA2Digest, exp.FarmFingerprint)
# Functions sqlglot reads as Anonymous, and the names of common masking macros' output.
DEFAULT_MASKING_FUNCTIONS = frozenset({
    "hash", "sha", "sha1", "sha2", "sha224", "sha256", "sha384", "sha512", "md5",
    "xxhash32", "xxhash64", "murmur_hash3", "crc32", "mask", "masked", "redact",
    "anonymize", "pseudonymize", "tokenize",
})


class FlowError(Exception):
    """The manifest or an option cannot be used; the message says how to fix it."""


@dataclass(frozen=True)
class Origin:
    node: str  # name of the table that carries the label
    column: str
    kind: str
    path: tuple[str, ...]  # table names from the labeled column to where it is now
    ids: tuple[str, ...]  # the same tables' dbt unique ids
    masked: bool = False  # a hash or masking function stands between the label and here
    counted: bool = False
    edges: frozenset[tuple[str, str]] = frozenset()
    ends: frozenset[str] = frozenset()
    proven: bool = True
    path_masked: bool = False


Taint = dict[tuple[str, str, bool], Origin]  # label identity and whether the value was counted


@dataclass(frozen=True)
class Finding:
    table: str  # the AI-facing table
    column: str
    origin: Origin
    why_ai_facing: str
    file: str
    line: int
    node_id: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.table, ascii_lower(self.column), self.origin.node, ascii_lower(self.origin.column))


@dataclass
class Node:
    unique_id: str
    name: str
    schema: str
    resource_type: str
    columns: list[str]
    tags: list[str]
    meta: dict
    file: str
    sql: str | None
    raw_sql: str
    language: str
    depends_on: list[str]
    database: str = ""
    preview_query: exp.Query | None = None


@dataclass
class Lineage:
    """Every node, upstream first, and the personal columns each one carries."""

    nodes: list[Node]
    ai: dict[str, str]  # unique id -> why it is AI-facing
    carried: dict[str, list[tuple[str, Origin]]]  # unique id -> (its column, the label that column carries)
    not_followed: list[tuple[Node, str]]  # (node, reason)
    dialect: str | None = None
    counted: dict[str, list[tuple[str, Origin]]] | None = None

    def is_leak(self, unique_id: str, origin: Origin) -> bool:
        return unique_id in self.ai and not origin.masked


@dataclass
class Result:
    findings: list[Finding]
    lineage: Lineage

    @property
    def ai_tables(self) -> list[str]:
        return sorted(node.name for node in self.lineage.nodes if node.unique_id in self.lineage.ai)

    @property
    def node_count(self) -> int:
        return len(self.lineage.nodes)

    @property
    def not_followed(self) -> list[str]:
        return [f"{node.name}: {reason}" for node, reason in self.lineage.not_followed]


def read_manifest(path: str | Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FlowError(f"{path} not found. Run `dbt compile` first, or point --manifest at manifest.json.") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise FlowError(f"{path} is not a dbt manifest: {error}") from None


def _meta(item: dict) -> dict:
    return {**(item.get("meta") or {}), **((item.get("config") or {}).get("meta") or {})}


def _tags(item: dict) -> list[str]:
    return list(item.get("tags") or []) + list((item.get("config") or {}).get("tags") or [])


def _is_flagged(item: dict, ai_tags: set[str]) -> bool:
    return _meta(item).get("ai_facing") is True or bool(ai_tags & set(_tags(item)))


def _nodes(manifest: dict) -> dict[str, Node]:
    nodes: dict[str, Node] = {}
    items = list(manifest.get("sources", {}).items()) + list(manifest.get("nodes", {}).items())
    for unique_id, item in items:
        if item.get("resource_type") not in ("model", "seed", "snapshot", "source"):
            continue
        name = table_name(item)
        if not name:
            continue
        columns = [c.get("name") or key for key, c in (item.get("columns") or {}).items()]
        sql = item.get("compiled_code") or item.get("compiled_sql")
        raw = item.get("raw_code") or item.get("raw_sql") or ""
        if sql is None and item.get("resource_type") == "model" and not re.search(r"{{|{%", raw):
            sql = raw  # plain SQL needs no compiling
        nodes[unique_id] = Node(
            unique_id, name, item.get("schema") or "", item["resource_type"], columns,
            _tags(item), _meta(item), item.get("original_file_path") or "", sql, raw,
            item.get("language") or "sql", list((item.get("depends_on") or {}).get("nodes") or []),
            item.get("database") or "",
        )
    return nodes


def _dialect(manifest: dict) -> str | None:
    adapter = (manifest.get("metadata") or {}).get("adapter_type")
    try:
        Dialect.get_or_raise(adapter)
    except (ValueError, TypeError):
        return None
    return adapter


def _order(nodes: dict[str, Node]) -> list[Node]:
    """Upstream tables before the models that read them."""
    done: dict[str, None] = {}

    def visit(unique_id: str, stack: tuple[str, ...]) -> None:
        if unique_id in done or unique_id in stack or unique_id not in nodes:
            return
        for parent in nodes[unique_id].depends_on:
            visit(parent, stack + (unique_id,))
        done[unique_id] = None

    for unique_id in nodes:
        visit(unique_id, ())
    return [nodes[u] for u in done]


def _ai_facing(manifest: dict, nodes: dict[str, Node], ai_tags: set[str]) -> dict[str, str]:
    """Unique id -> why it is AI-facing."""
    ai: dict[str, str] = {}
    for unique_id, node in nodes.items():
        if node.resource_type != "source" and (node.meta.get("ai_facing") is True or ai_tags & set(node.tags)):
            ai[unique_id] = "tagged for AI" if ai_tags & set(node.tags) else "marked ai_facing"
    for exposure in (manifest.get("exposures") or {}).values():
        if _is_flagged(exposure, ai_tags):
            for unique_id in (exposure.get("depends_on") or {}).get("nodes") or []:
                if unique_id in nodes:
                    ai.setdefault(unique_id, f"read by the {exposure.get('name')} exposure")
    return ai


def _physical_tables(tree: exp.Expr, dialect: str | None):
    return (table for table in tree.find_all(exp.Table)
            if isinstance(table.this, exp.Identifier) and not _is_cte_reference(table, dialect or ""))


class _Analysis:
    def __init__(self, nodes: dict[str, Node], labels: list[Label], masking: frozenset[str], dialect: str | None,
                 relation_paths: dict[str, RelationPath] | None = None, *, trace: bool = False):
        self.nodes = nodes
        self.trace = trace
        self.labels = labels
        self.masking = masking
        self.dialect = dialect
        self.relation_paths = relation_paths
        self.column_key = (partial(_column_key, Dialect.get_or_raise(dialect))
                           if relation_paths is not None else ascii_lower)
        # Per table: normalized column name -> (name, taint), in column order.
        self.outputs: dict[str, dict[str, tuple[str, Taint]]] = {}
        self.not_followed: list[tuple[Node, str]] = []

    def own_label(self, node: Node, column: str) -> Origin | None:
        table = Table(node.schema, node.name, [])
        if self.relation_paths is None:
            matching = [label for label in self.labels if label.matches(table, column)]
        else:
            key = self.column_key(column)
            matching = [label for label in self.labels if label.matches(table, column)
                        and (label.source == "config" or self.column_key(label.column) == key)]
        if not matching:
            return None
        label = max(matching, key=lambda m: m.specificity)
        return Origin(node.name, column, label.kind, (node.name,), (node.unique_id,))

    def run(self, order: list[Node]) -> None:
        for node in order:
            computed: dict[str, tuple[str, Taint]] = {}
            if node.resource_type == "model":
                computed = self._model_outputs(node)
            for column in node.columns:
                computed.setdefault(self.column_key(column), (column, {}))
            outputs: dict[str, tuple[str, Taint]] = {}
            for key, (name, taint) in computed.items():
                taint = {k: _through(o, node, trace=self.trace) for k, o in taint.items()}
                label = self.own_label(node, name)
                if label:
                    taint.setdefault((node.unique_id, self.column_key(label.column), False), label)
                outputs[key] = (name, taint)
            self.outputs[node.unique_id] = outputs

    def _model_outputs(self, node: Node) -> dict[str, tuple[str, Taint]]:
        if node.language != "sql":
            self.not_followed.append((node, f"{node.language} models cannot be followed"))
            return {}
        if node.sql is None:
            self.not_followed.append((node, "no compiled SQL; run `dbt compile` and use its manifest.json"))
            return {}
        try:
            return _ModelAnalysis(self, node).outputs()
        except _NotSelect:
            self.not_followed.append((node, "could not read its SQL (the model is not a SELECT)"))
        except SqlglotError as error:
            self.not_followed.append((node, _unreadable(error)))
        return {}


class _NotSelect(Exception):
    pass


def _unreadable(error: SqlglotError) -> str:
    # sqlglot's message can quote the SQL, literals included, and a reason goes into the
    # reports and the graph, which hold names only, so it gives where reading stopped instead.
    where = error.errors[0] if isinstance(error, ParseError) and error.errors else {}
    if where.get("line"):
        return f"could not read its SQL (stopped at line {where['line']}, column {where['col']} of its compiled SQL)"
    return "could not read its SQL"


def _through(origin: Origin, node: Node, *, trace: bool) -> Origin:
    if origin.ids[-1] == node.unique_id:
        return origin
    if not trace or not origin.proven:
        return replace(origin, path=origin.path + (node.name,), ids=origin.ids + (node.unique_id,))
    ends = origin.ends or frozenset({origin.ids[-1]})
    edges = origin.edges | {(parent, node.unique_id) for parent in ends if parent != node.unique_id}
    return replace(origin, path=origin.path + (node.name,), ids=origin.ids + (node.unique_id,),
                   edges=frozenset(edges), ends=frozenset({node.unique_id}))


def _merge(*taints: Taint) -> Taint:
    """The first origin of each label, except that an unmasked one replaces a masked one."""
    merged: Taint = {}
    for taint in taints:
        for key, origin in taint.items():
            if key not in merged:
                merged[key] = origin
            else:
                previous = merged[key]
                chosen = origin if previous.masked and not origin.masked else previous
                proven = [item for item in (previous, origin) if item.proven]
                if proven and (previous.edges or origin.edges or previous.ends or origin.ends or
                               not previous.proven or not origin.proven):
                    route = next((item for item in proven if not item.path_masked), proven[0])
                    merged[key] = replace(chosen, path=route.path, ids=route.ids, proven=True,
                                          path_masked=route.path_masked,
                                          edges=frozenset().union(*(item.edges for item in proven)),
                                          ends=frozenset().union(*(item.ends or frozenset({item.ids[-1]}) for item in proven)))
                else:
                    merged[key] = chosen
    return merged


def _value_provenance(merged: Taint, values: Taint) -> Taint:
    result = {}
    for key, origin in merged.items():
        source = values.get(key)
        if source is not None and source.proven:
            result[key] = replace(origin, path=source.path, ids=source.ids, edges=source.edges, ends=source.ends,
                                  proven=True, path_masked=source.path_masked)
        else:
            result[key] = replace(origin, edges=frozenset(), ends=frozenset(), proven=False)
    return result


def _masked(taint: Taint) -> Taint:
    return {key: replace(origin, masked=True, path_masked=True) for key, origin in taint.items()}


class _ModelAnalysis:
    def __init__(self, analysis: _Analysis, node: Node):
        self.analysis = analysis
        self.node = node
        self.sources: dict[str, Node] = {}  # placeholder table name -> the dbt node it stands for
        self.memo: dict[int, list[tuple[str, Taint]]] = {}
        self.dialect = analysis.dialect

    def outputs(self) -> dict[str, tuple[str, Taint]]:
        parsed = self.node.preview_query
        tree = parsed.copy() if parsed is not None else sqlglot.parse_one(self.node.sql, read=self.dialect)
        if self.analysis.relation_paths is not None:
            tree = normalize_identifiers(tree.unnest(), dialect=self.dialect)
        self._replace_tables(tree)
        schema = {
            placeholder: {name: "UNKNOWN" for name, _ in self.analysis.outputs[n.unique_id].values()}
            for placeholder, n in self.sources.items()
            if self.analysis.outputs.get(n.unique_id)
        }
        tree = qualify(tree, schema=schema, dialect=self.dialect, validate_qualify_columns=False,
                       allow_partial_qualification=self.analysis.relation_paths is not None)
        scope = build_scope(tree)
        if scope is None:
            raise _NotSelect
        return {self.analysis.column_key(name): (name, taint) for name, taint in self._scope_outputs(scope)}

    def _replace_tables(self, tree: exp.Expression) -> None:
        """Swap each table a model reads for a placeholder that names its dbt node.

        dbt writes tables as ``database.schema.name``, which sqlglot cannot match to
        the manifest's column lists. A placeholder with the original name as alias keeps
        every column reference below valid.
        """
        upstream = [self.analysis.nodes[u] for u in self.node.depends_on if u in self.analysis.nodes]
        exact = self.analysis.relation_paths
        paths = [(node, exact[node.unique_id]) for node in upstream if node.unique_id in exact] if exact is not None else []
        for table in list(_physical_tables(tree, self.dialect)):
            if exact is not None:
                matches = [n for n, path in paths if _bound_relation(table, n.unique_id, path, preview=True)]
            else:
                name = ascii_lower(table.name)
                schema = table.args.get("db")
                matches = [n for n in upstream if ascii_lower(n.name) == name]
                if schema is not None and len(matches) > 1:
                    matches = [n for n in matches if ascii_lower(n.schema) == ascii_lower(schema.name)] or matches
            if not matches or (exact is not None and len(matches) != 1):
                relation = exp.table_name(table, dialect=self.dialect)
                reason = (f"cannot uniquely bind {relation} to a dbt dependency" if matches
                          else f"reads {relation}, which dbt does not list as a dependency")
                self.analysis.not_followed.append((self.node, reason))
                continue
            placeholder = f"__t{len(self.sources)}"
            self.sources[placeholder] = matches[0]
            alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name, quoted=True))
            replacement = exp.Table(this=exp.to_identifier(placeholder, quoted=True), alias=alias)
            for key in ("pivots", "joins", "laterals"):
                if table.args.get(key):
                    replacement.set(key, table.args[key])
            table.replace(replacement)

    def _scope_outputs(self, scope: Scope) -> list[tuple[str, Taint]]:
        cached = self.memo.get(id(scope))
        if cached is not None:
            return cached
        self.memo[id(scope)] = []  # a recursive CTE reads its own, still empty, output
        if isinstance(scope.expression, exp.SetOperation):
            arms = [self._scope_outputs(arm) for arm in scope.set_operation_scopes]
            if self.analysis.relation_paths is not None and scope.expression.args.get("by_name"):
                values = arms if isinstance(scope.expression, exp.Union) else arms[:1]
                named = [{self.analysis.column_key(name): taint for name, taint in arm} for arm in values]
                headings = _set_names(scope, MappingSchema(dialect=self.dialect))
                result = [(name, _merge(*(arm.get(self.analysis.column_key(name), {}) for arm in named)))
                          for name in dict.fromkeys(headings) if name and name != "*"]
            else:
                first = arms[0]
                result = [
                    (name, _merge(taint, *(arm[i][1] for arm in arms[1:] if i < len(arm))))
                    for i, (name, taint) in enumerate(first)
                ]
                if self.analysis.trace and not isinstance(scope.expression, exp.Union):
                    result = [(name, _value_provenance(taint, first[i][1]))
                              for i, (name, taint) in enumerate(result)]
        else:
            result = []
            for projection in scope.expression.expressions:
                if isinstance(projection, exp.Star) or (
                    isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
                ):
                    qualifier = projection.table if isinstance(projection, exp.Column) else ""
                    result += self._star(scope, qualifier)
                else:
                    result.append((projection.alias_or_name, self._taint(projection, scope)))
        self.memo[id(scope)] = result
        return result

    def _source_columns(self, source: Scope | exp.Table) -> list[tuple[str, Taint]]:
        if isinstance(source, Scope):
            return self._scope_outputs(source)
        upstream = self.sources.get(source.name)
        if upstream is None:
            return []
        return list(self.analysis.outputs.get(upstream.unique_id, {}).values())

    def _star(self, scope: Scope, qualifier: str) -> list[tuple[str, Taint]]:
        """A star qualify could not expand: take every column the sources are known to have."""
        result: list[tuple[str, Taint]] = []
        for alias, source in scope.sources.items():
            if not qualifier or alias == qualifier:
                result += self._source_columns(source)
        return result

    def _column_taint(self, column: exp.Column, scope: Scope) -> Taint:
        key = self.analysis.column_key
        name = key(column.name)
        current: Scope | None = scope
        while current is not None:
            if column.table:
                sources = [current.sources[column.table]] if column.table in current.sources else []
            else:
                sources = list(current.sources.values())
            found = [
                taint for source in sources for candidate, taint in self._source_columns(source) if key(candidate) == name
            ]
            if found:
                return _merge(*found)
            if sources:
                return {}
            current = current.parent
        return {}

    def _clears(self, node: exp.Expression) -> bool:
        if isinstance(node, CLEARING_NODES):
            return True
        return isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)) and ascii_lower(node.name) in CLEARING_FUNCTIONS

    def _masks(self, node: exp.Expression) -> bool:
        if isinstance(node, MASKING_NODES):
            return True
        return isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)) and ascii_lower(node.name) in self.analysis.masking

    def _taint(self, node: exp.Expression, scope: Scope) -> Taint:
        if isinstance(node, exp.Column):
            return {} if isinstance(node.this, exp.Star) else self._column_taint(node, scope)
        if self._clears(node):
            if self.analysis.trace and isinstance(node, (exp.Count, exp.ApproxDistinct)):
                inputs = _merge(*(self._taint(child, scope) for child in node.iter_expressions()))
                return _merge(*({(key[0], key[1], True): replace(origin, masked=True, path_masked=True, counted=True)}
                                for key, origin in inputs.items()))
            return {}
        if self._masks(node):
            return _masked(_merge(*(self._taint(child, scope) for child in node.iter_expressions())))
        if isinstance(node, exp.Select) or isinstance(node, exp.SetOperation):
            inner = next((s for s in scope.subquery_scopes if s.expression is node), None)
            return _merge(*(t for _, t in self._scope_outputs(inner))) if inner else {}
        if isinstance(node, exp.Window):
            return self._taint(node.this, scope)
        if isinstance(node, exp.Case):
            branches = [self._taint(i.args["true"], scope) for i in node.args.get("ifs") or []]
            return _merge(*branches, self._taint(node.args["default"], scope) if node.args.get("default") else {})
        if isinstance(node, exp.If):
            return _merge(*(self._taint(node.args[k], scope) for k in ("true", "false") if node.args.get(k)))
        return _merge(*(self._taint(child, scope) for child in node.iter_expressions()))


def follow(
    manifest: dict,
    labels: list[Label],
    *,
    ai_tags: tuple[str, ...] = DEFAULT_AI_TAGS,
    masking_functions: frozenset[str] = frozenset(),
    _trace: bool = False,
) -> Lineage:
    """Every node and the personal columns it carries, masked or not."""
    return _follow(manifest, _nodes(manifest), labels, ai_tags, masking_functions, trace=_trace)


def _follow(manifest: dict, nodes: dict[str, Node], labels: list[Label], ai_tags: tuple[str, ...],
            masking_functions: frozenset[str], *, relation_paths: dict[str, RelationPath] | None = None,
            trace: bool = False) -> Lineage:
    analysis = _Analysis(nodes, labels, DEFAULT_MASKING_FUNCTIONS | {f.lower() for f in masking_functions},
                         _dialect(manifest), relation_paths, trace=trace)
    order = _order(nodes)
    analysis.run(order)
    carried = {node.unique_id: [(name, origin) for name, taint in analysis.outputs[node.unique_id].values()
                                for origin in taint.values() if not trace or not origin.counted] for node in order}
    counted = ({node.unique_id: [(name, origin) for name, taint in analysis.outputs[node.unique_id].values()
                                 for origin in taint.values() if origin.counted] for node in order} if trace else None)
    return Lineage(order, _ai_facing(manifest, nodes, set(ai_tags)), carried, analysis.not_followed, analysis.dialect, counted)


def check(
    manifest: dict,
    labels: list[Label],
    *,
    ai_tags: tuple[str, ...] = DEFAULT_AI_TAGS,
    masking_functions: frozenset[str] = frozenset(),
    _trace: bool = False,
) -> Result:
    """Every personal column that reaches an AI-facing table without being masked."""
    lineage = follow(manifest, labels, ai_tags=ai_tags, masking_functions=masking_functions, _trace=_trace)
    findings = [
        Finding(node.name, name, origin, lineage.ai[node.unique_id], node.file, _line(node, name), node.unique_id)
        for node in lineage.nodes
        for name, origin in lineage.carried[node.unique_id]
        if lineage.is_leak(node.unique_id, origin)
    ]
    findings.sort(key=lambda f: (f.table, f.column, f.origin.node, f.origin.column))
    return Result(findings, lineage)


def _personal_columns(lineage: Lineage, unique_id: str) -> list[dict]:
    return [
        {
            "column": name,
            "from": {"node": origin.ids[0], "column": origin.column, "kind": origin.kind},
            "path": list(origin.ids),
            "masked": origin.masked,
            "leak": lineage.is_leak(unique_id, origin),
        }
        for name, origin in lineage.carried[unique_id]
    ]


def graph(lineage: Lineage) -> dict:
    """The JSON graph: nodes, edges, personal and direct column lineage, and nodes not followed.

    It holds names, kinds and file paths only: no SQL, no description and no value. Nodes
    come upstream first, and every other mention of a node is its dbt unique id.
    """
    known = {node.unique_id for node in lineage.nodes}
    return {
        "version": GRAPH_VERSION,
        "nodes": [
            {
                "id": node.unique_id,
                "name": node.name,
                "kind": node.resource_type,
                "file": node.file,
                "ai_facing": node.unique_id in lineage.ai,
                "why_ai_facing": lineage.ai.get(node.unique_id),
                "personal_columns": _personal_columns(lineage, node.unique_id),
            }
            for node in lineage.nodes
        ],
        "edges": [
            {"from": parent, "to": node.unique_id}
            for node in lineage.nodes
            for parent in node.depends_on
            if parent in known
        ],
        "not_followed": [{"node": node.unique_id, "reason": reason} for node, reason in lineage.not_followed],
        "columns": direct_columns(lineage.nodes, lineage.dialect),
    }


def _line(node: Node, column: str) -> int:
    pattern = re.compile(rf"\b{re.escape(column)}\b", re.IGNORECASE)
    for number, text in enumerate(node.raw_sql.splitlines(), 1):
        if pattern.search(text) and not text.lstrip().startswith("--"):
            return number
    return 1


def new_findings(head: Result, base: Result) -> list[Finding]:
    """Findings in ``head`` that ``base`` did not already have."""
    known = {f.key for f in base.findings}
    return [f for f in head.findings if f.key not in known]
