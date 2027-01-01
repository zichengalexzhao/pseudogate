"""Closed operational vocabulary for PHI trace slots. No free-text exceptions."""

from __future__ import annotations

import re

# Compose an action and resource from public vocabulary. Syntax alone would
# admit names, access tokens and tenant-specific labels.
ACTIONS = frozenset("""
add archive book cancel check close create delete describe fetch find get list load lookup
open read remove reserve retry run save schedule search send show submit update validate verify
""".split())
RESOURCES = frozenset("""
account answers appointment availability balance booking calendar case claim claims customer
document events file files inventory invoice invoices item items message messages order orders
patient patients payment payments product products profile queue record records refund refunds
report reservation route shipment slot slots status stock task ticket tickets transaction
transactions user users visit weather
""".split())
TOOLS = frozenset(f"{verb}_{noun}" for verb in ACTIONS for noun in RESOURCES)
OPERATIONS = frozenset({"chat", "completion", "embedding", "generate", "rerank", "retrieve", "search"})
EVENTS = frozenset({"TOOL", "FUNCTION", "SPAN", "GENERATION", "RETRIEVER", "AGENT", "CHAIN", "EVENT"})


def readable(value: str, allowed: frozenset[str] | None) -> bool:
    if allowed is not None:
        return value in allowed
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z_.-]{0,62}", value):
        return False
    words = re.sub(r"([a-z])([A-Z])", r"\1_\2", value).lower().replace("-", "_").replace(".", "_")
    return words in TOOLS or words in OPERATIONS


def slot(parent, key, path):
    kind = parent.get("type", parent.get("role"))
    if key == "name":
        return kind in ("tool", "tool_call", "function", "tool_result", "function_call") or (
            kind is None and path and path[-1] in ("function", "function_call", "tool_calls")
            and isinstance(parent.get("arguments"), (dict, str))
        ) or (kind is None and path and path[-1] == "tool_calls" and isinstance(parent.get("args"), dict))
    return key in ("tool", "tool_name", "function_name") and (
        kind in ("tool", "tool_call", "function", "tool_result", "function_call")
        or any(k in parent for k in ("arguments", "args", "tool_call_id", "status_code"))
    )


_TEXT_TYPES = {
    "duckdb": r"VARCHAR|TEXT|STRING",
    "postgres": r"TEXT|(?:CHARACTER VARYING|VARCHAR)(?:\([0-9]+\))?",
    "mysql": r"(?:TINY|MEDIUM|LONG)?TEXT|VARCHAR(?:\([0-9]+\))?",
    "bigquery": r"STRING(?:\([0-9]+\))?",
}


def observation_columns(table, dialect):
    if not re.fullmatch(r"(?:[a-z]+_)?observations", table.name):
        return {}
    visible = {c.name: c for c in table.columns if not c.hidden and c.change not in ("removed", "withheld")}
    if not {"trace_id", "type", "name", "input", "output"} <= visible.keys():
        return {}
    name, kind = visible["name"], visible["type"]
    # A name-based classification also applies to UUID and numeric columns.
    # Only physical scalar strings can use the operations below. A dynamic
    # SQLite declaration cannot establish the storage class of each cell.
    pattern = _TEXT_TYPES.get(dialect)
    if not pattern or any(
        c.dynamic or c.sample_as_json or not re.fullmatch(pattern, c.type.strip().upper())
        for c in (name, kind)
    ):
        return {}
    if (name.labelled or kind.labelled or name.key or kind.key or name.change != "fake"
            or name.kind != "PERSON" or kind.change != "clean" or name.detected != "name"):
        return {}
    return visible


def observation_projection(tree, sources, dialect):
    """Restrict exceptions to plain, single-source observation projections."""
    from sqlglot import exp

    if len(sources) != 1 or not isinstance(tree, exp.Select):
        return ()
    node, table = sources[0]
    if (not tree.args.get("from_") or tree.args["from_"].this is not node
            or any(tree.args.get(k) for k in ("joins", "laterals", "with_", "group", "distinct"))):
        return ()
    visible = observation_columns(table, dialect)
    if not visible:
        return ()
    # Filtering or ordering on the name must keep the ordinary stand-in
    # semantics. Do not substitute labels inside those expressions.
    for clause in ("where", "order", "qualify", "having"):
        expr = tree.args.get(clause)
        if expr is not None and any(c.name.lower() == "name" for c in expr.find_all(exp.Column)):
            return ()
    fields = []
    for item in tree.expressions:
        if isinstance(item, exp.Star) and not any(item.args.values()):
            fields.extend(visible)
        elif isinstance(item, exp.Column) and item.name in visible and not item.args.get("db"):
            fields.append(item.name)
        else:
            return ()
    if fields.count("name") != 1 or fields.count("type") != 1 or len(set(fields)) != len(fields):
        return ()
    return tuple(fields)


def observation_name(fallback, dialect):
    """Emit canonical constants for approved combinations, never a raw name.

    CASE avoids returning noncanonical source text even under a database
    collation which considers two different strings equal.
    """
    from sqlglot import exp

    def exact(value):
        # Compare bytes even when the database ignores case or accents.
        if dialect == "postgres":
            return exp.Anonymous(this="convert_to", expressions=[value, exp.Literal.string("UTF8")])
        if dialect == "bigquery":
            return exp.Cast(this=value, to=exp.DataType.build("BYTES", dialect=dialect))
        return exp.Anonymous(this={"duckdb": "encode", "mysql": "hex"}[dialect], expressions=[value])

    def choices(source, labels):
        expression = exp.Case(this=exact(source))
        for label in sorted(labels):
            expression = expression.when(exact(exp.Literal.string(label)), exp.Literal.string(label), copy=False)
        return expression

    # Match complete components including the separator. An unrecognized
    # component makes the concatenation NULL and uses the original fallback.
    name = exp.column("name", quoted=True)
    if dialect == "postgres":
        name = exp.Collate(this=name, expression=exp.to_identifier("C", quoted=True))
    split = exp.StrPosition(this=name.copy(), substr=exp.Literal.string("_"))
    prefix = exp.Substring(this=name.copy(), start=exp.Literal.number(1), length=split.copy())
    suffix = exp.Substring(this=name.copy(), start=split + 1)
    action = choices(prefix, [verb + "_" for verb in ACTIONS])
    resource = choices(suffix, RESOURCES)
    operation = exp.Concat(expressions=[action, resource], safe=False, coalesce=False)
    def event(*kinds):
        return exact(exp.column("type", quoted=True)).isin(*(exact(exp.Literal.string(k)) for k in kinds))

    public = (exp.Case()
              .when(event("SPAN", "TOOL", "FUNCTION"), operation)
              .when(event("GENERATION", "RETRIEVER"), choices(name, OPERATIONS)))
    return exp.Coalesce(this=public, expressions=[fallback])
