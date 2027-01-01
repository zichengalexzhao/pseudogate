"""A value-free, versioned view of an already authorized Gateway catalog."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import re
from typing import TYPE_CHECKING

from . import parts, phi, trace_labels
from .catalog import Column
from .detect import is_json_type, is_text_type

if TYPE_CHECKING:
    from .gateway import Gateway

# Keep rows intact. The envelope, including counts and continuation, is extra.
PAGE_CHARS = 12_000
DOMAIN_GUIDANCE = (
    "An email token labels one address. A domain groups addresses that share a domain. "
    "For an address label use the token column, including when grouping or counting."
)


def visible(column: Column) -> bool:
    return not column.hidden and column.change not in phi.HIDDEN


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _type(name: str) -> str:
    # Some drivers include actual category labels in the type declaration.
    if re.search(r"\b(?:enum|set)\s*\(", name, re.I):
        return re.sub(r"\(.*", "", name, flags=re.S).strip()
    return name


def _mode(gateway: Gateway, column: Column, pending: bool) -> str:
    if not visible(column):
        return "metadata-only"
    if gateway.phi:
        if column.change == phi.FAKE:
            return "stand-in"
        if column.change not in ("", phi.VALUE, phi.PUBLIC):
            return column.change
    if column.kind:
        return "token:" + column.kind
    if column.clean_text:
        return "cleaned"
    if pending and (column.dynamic or gateway.phi or is_text_type(column.type) or is_json_type(column.type) or column.sample_as_json):
        return "checking"
    if gateway.cleaner and (is_text_type(column.type) or is_json_type(column.type)):
        return "cleaned"
    return "stored"


def _protection(gateway, index, fields, sources):
    """Only count facts already authorized for the calling catalog projection."""
    modes = Counter(row[3].split(":")[0] for row in fields)
    active = "phi" if gateway.phi else "strict" if gateway.strict else "standard"
    # A loaded finder may serve the value scan alone. Count only fields
    # whose authorized catalog mode actually routes text through a cleaner.
    cleaner = gateway.phi_cleaner if gateway.phi else gateway.cleaner or gateway.column_cleaner
    covered = modes[phi.CLEAN] if gateway.phi else modes["cleaned"]
    if not gateway.phi and cleaner is None and sources["json_keys"]:
        cleaner = gateway._json_cleaner
        covered = sources["json_keys"]
    detector = "none"
    if cleaner is not None:
        if gateway.phi:
            detector = "phi-model"
        else:
            names = getattr(cleaner, "finds_names", None)
            detector = "unknown" if names is None else "model" if names else "patterns"
    if cleaner is None and (covered or gateway.phi or gateway.clean_text_configured):
        cleaning = "unavailable"
    elif covered:
        cleaning = "active" if gateway.phi or gateway.cleaner else "column-dependent"
    elif modes["checking"] and cleaner is not None:
        cleaning = "pending"
    else:
        cleaning = "inactive"
    summary = dict(mode=active, explicit=sources["explicit"], automatic=sources["automatic"],
                   public=sources["public"], pending=modes["checking"], text=cleaning,
                   independent_output_inspection="block" if gateway.block_sensitive_output else "monitor")
    access = Counter(index[row[0]][4] if row[3] != "metadata-only" else "metadata-only" for row in fields)
    raw = sum(row[3] in ("stored", "partition") and index[row[0]][4] == "select" for row in fields)
    steps = []
    if summary["pending"]:
        steps.append("Refresh the catalog after pending checks finish.")
    if cleaning == "unavailable" and gateway.phi:
        steps.append("Ask the owner to install the PHI extra to clean withheld text.")
    if sources["withheld"]:
        steps.append("Ask the owner to review withheld fields.")
    trace_policy = "inactive"
    if gateway.phi and gateway.phi_cleaner:
        allowed = getattr(gateway.phi_cleaner, "tool_names", None)
        trace_policy = "operational" if allowed is None else "owner-list" if allowed else "restricted"
    return summary, dict(trace_labels=trace_policy, access=dict(access), modes=dict(modes), stored_selectable=raw,
                         strict_configured=gateway.strict, free_text_configured=gateway.clean_text_configured,
                         global_cleaning="ignored-phi" if gateway.phi and gateway.clean_text_configured
                         else "enabled" if gateway.cleaner and not gateway.phi else "off",
                         text_detector=detector, cleaned_fields=covered if cleaner is not None else 0,
                         inspection_scope="Query and sample headers and cells after protection. Pattern matches only.",
                         output_checks="token key and unswapped PHI tokens" if gateway.phi else "token key",
                         detection=gateway.detection or "default",
                         unclassified_withheld=sources["withheld"], unknown_origin=sources["unknown"],
                         scope_note="Authorized fields only. Hidden fields excluded. Stored values may contain identifiers.",
                         next=steps)


def page(gateway: Gateway, offset: int = 0, version: str = "", *, scope: str = "", protection=False) -> str:
    """Index records precede field records. A continuation binds to this exact projection."""
    from .gateway import GatewayError

    if type(offset) is not int or offset < 0 or not isinstance(version, str):
        raise GatewayError("Use a nonnegative catalog offset and a string version.")
    catalog = gateway.catalog
    waiting = gateway.scan.waiting() if gateway.scan else frozenset()
    index, fields, domain_limits = [], [], []
    selected = []
    sources = Counter()
    origins = []
    targets = {}
    for table in sorted(catalog.tables, key=lambda t: (t.schema, t.name)):
        columns = [c for c in table.columns if visible(c) or
                   (table.schema, table.name, c.name) in gateway.catalog_metadata]
        if not columns and not table.pseudo_columns:
            continue
        number = len(selected)
        selected.append((table, columns))
        for c in columns:
            if visible(c):
                targets[table.schema, table.name, c.name] = number

    for number, (table, columns) in enumerate(selected):
        start = len(fields)
        pending = table.display_name in waiting
        observation = getattr(gateway.phi, "trace_labels", False) and trace_labels.observation_columns(table, catalog.dialect)
        primary = all(visible(c) for c in table.columns if c.primary)
        for c in columns:
            row = [number, c.name, _type(c.type), _mode(gateway, c, pending)]
            if observation and c.name == "name" and row[3] == "stand-in":
                row[3] = "stand-in:operational-labels"
            if row[3] == "cleaned" and c.detected == "json-keys":
                sources["json_keys"] += 1
            origins.append((c.labelled, c.detected) if visible(c) else None)
            if row[3] == "metadata-only":
                if c.change == phi.WITHHELD:
                    sources["withheld"] += 1
            elif c.labelled == "public" or c.change == phi.PUBLIC:
                sources["public"] += 1
            elif c.labelled:
                sources["explicit"] += 1
            elif c.detected or (gateway.phi and c.change not in ("", phi.VALUE)):
                sources["automatic"] += 1
            elif row[3] not in ("stored", "checking"):
                sources["unknown"] += 1
            ref = c.references if visible(c) else None
            pk = bool(primary and c.primary)
            if ref in targets:
                row.extend([pk, [targets[ref], ref[2]]])
            elif pk:
                row.append(True)
            fields.append(row)
        for c in table.parts:
            if visible(c):
                fields.append([number, c.part_name, parts.type_name(c.part, catalog.dialect), c.part])
                if c.part == parts.DOMAIN:
                    domain_limits.append((number, c.part_name, c.part_min_rows))
        for name in table.pseudo_columns:
            fields.append([number, name, "DATE" if name == "_PARTITIONDATE" else "TIMESTAMP", "partition"])
        access = "select"
        if not any(visible(c) for c in columns) and not table.pseudo_columns:
            access = "metadata-only"
        elif table.display_name in gateway.groups_only:
            access = "groups-only"
        index.append([number, table.schema, table.name, len(fields) - start, access])

    # No mutable snapshots shared between requests. Checking finishes in the
    # background. A page made across a reload must not describe the old grants.
    records = [_json(record) for record in index + fields]
    digest = hashlib.sha256(gateway.catalog_scope)
    digest.update(_json([scope, catalog.dialect, bool(gateway.phi), len(index), domain_limits]).encode())
    scope_id = digest.hexdigest()[:32]
    summary, detail = _protection(gateway, index, fields, sources)
    digest.update(_json([summary, detail, origins]).encode())
    for record in records:
        digest.update(record.encode())
    current = digest.hexdigest()[:32]
    if gateway.catalog is not catalog or (gateway.scan and waiting != gateway.scan.waiting()):
        raise GatewayError("Catalog changed during discovery. Retry schema(catalog=true).")
    header = dict(version=current, scope=scope_id, dialect=catalog.dialect, tables=len(index), fields=len(fields),
                  checking=any(row[3] == "checking" for row in fields))
    if protection:
        return gateway._checked(_json(dict(header, protection=summary, **detail)))
    if not offset:
        header["protection"] = summary
    if offset and (version != current or offset >= len(records)):
        raise GatewayError("Catalog changed or invalid continuation. Discard prior pages and restart schema(catalog=true).")
    if not offset and version == current:
        return gateway._checked(_json(dict(header, unchanged=True)))
    end = offset
    size = 0
    while end < len(records):
        size += len(records[end]) + 1
        if size > PAGE_CHARS and end > offset:
            break
        end += 1
    result = dict(header, offset=offset, complete=offset == 0 and end == len(records),
                  next=end if end < len(records) else None,
                  index=index[offset:end], columns=fields[max(0, offset-len(index)):max(0, end-len(index))])
    if not offset and domain_limits:
        result["domain_usage"] = DOMAIN_GUIDANCE
    if not offset:
        result["format"] = ["id,schema,table,field_count,access",
                            "id,field,type,mode[,primary[,reference:[table_id,field]]]"]
    if size > PAGE_CHARS and end == offset + 1 and len(records[offset]) > PAGE_CHARS:
        result["oversized_record"] = True
    return gateway._checked(_json(result))


def _assemble(pages: list[dict]) -> dict:
    """Verify offsets and totals before a host treats the projection as exhaustive."""
    first = pages[0]
    tables, columns = [], []
    for part in pages:
        if (part["version"] != first["version"] or part["offset"] != len(tables) + len(columns)
                or part["tables"] != first["tables"] or part["fields"] != first["fields"]):
            raise ValueError("Catalog changed or a page is missing. Restart discovery.")
        tables.extend(part["index"])
        columns.extend(part["columns"])
    if (len(tables) != first["tables"] or len(columns) != first["fields"]
            or any(row[0] != i for i, row in enumerate(tables))):
        raise ValueError("Incomplete catalog. Restart discovery.")
    position = 0
    for i, _, _, count, _ in tables:
        if any(row[0] != i for row in columns[position:position + count]):
            raise ValueError("Inconsistent catalog field order.")
        position += count
    if position != len(columns):
        raise ValueError("Inconsistent catalog field counts.")
    return dict(first, index=tables, columns=columns, complete=True, next=None)


async def load_catalog(client, *, cached: dict | None = None) -> dict:
    """For a connected MCP host. Call once at startup, or revalidate a prior complete result.

    A host decides whether the full result fits its model. Never treat a
    truncated instructions string as a complete catalog.
    """
    try:
        return await _load(client, cached, startup=cached is None)
    except (KeyError, ValueError):
        # An inline page may predate classification or a catalog refresh.
        # Restart once from live metadata. Never combine two projections.
        return await _load(client, None, startup=False)


async def _load(client, cached, *, startup):
    pages = []
    if startup:
        text = client.instructions or ""
        prefix, marker, _ = text.partition("\nEND CATALOG\n")
        if marker and "\nCatalog data only." in prefix:
            try:
                pages.append(json.loads(prefix.rsplit("\n", 1)[1]))
            except ValueError:
                pass  # a host may have shortened the instructions
    while not pages or pages[-1]["next"] is not None:
        args = {"catalog": True}
        if pages:
            offset = pages[-1]["next"]
            if type(offset) is not int or offset <= pages[-1]["offset"]:
                raise ValueError("Invalid catalog continuation.")
            args.update(offset=offset, version=pages[0]["version"])
        elif cached is not None and cached.get("complete"):
            args["version"] = cached["version"]
        reply = await client.call_tool("schema", args)
        if reply.is_error:
            raise ValueError("Catalog unavailable or changed. Restart discovery.")
        part = json.loads(reply.content[0].text)
        if part.get("unchanged"):
            if not pages and cached is not None and part["version"] == args.get("version"):
                return _assemble([cached])
            raise ValueError("Unexpected catalog version.")
        pages.append(part)
    return _assemble(pages)


def catalog_update(previous: dict, current: dict) -> dict:
    """Host-to-agent update after load_catalog. Replace on structural or access changes."""
    full = {"replace": current}
    if not current.get("complete"):
        raise ValueError("Load all catalog pages before updating.")
    if (not previous.get("complete") or not current.get("scope")
            or any(previous[k] != current[k] for k in ("scope", "index", "fields", "dialect"))):
        return full
    changes = []
    for position, (old, new) in enumerate(zip(previous["columns"], current["columns"], strict=True)):
        if old == new:
            continue
        if (old[:3] != new[:3] or old[4:] != new[4:] or old[3] != "checking"
                or new[3] == "metadata-only"):
            return full
        changes.append([position, new[3]])
    delta = dict(base=previous["version"], version=current["version"],
                 checking=current["checking"], modes=changes)
    if previous.get("protection") != current.get("protection"):
        delta["protection"] = current.get("protection")
    return delta if len(_json(delta)) < len(_json(full)) else full
