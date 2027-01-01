"""Terminal client. One JSON reply per request, using the same Gateway as MCP."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import os
import tempfile
from pathlib import Path

from . import __version__, discovery
from .fakes import shown_tokens
from .audit import Entry
from .gateway import GatewayError, STORED_TEXT_NOTE


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can quote an entire URL or password.
        raise ValueError("invalid arguments")


def _value(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (list, tuple)):
        return [_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _value(item) for key, item in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


def _error(code, message, step):
    return {"ok": False, "error": {"code": code, "message": message, "next": step}}


def request(gateway, item):
    if not isinstance(item, dict):
        return _error("request", "Expected a JSON object.", "Send a catalog or query request.")
    op = item.get("op")
    try:
        if item == {"op": "protection"}:
            return {"ok": True, "report": json.loads(gateway.schema(protection=True))}
        if op == "catalog" and item.keys() <= {"op", "offset", "version"}:
            page = gateway.schema(catalog=True, offset=item.get("offset", 0), version=item.get("version", ""))
            return {"ok": True, "catalog": json.loads(page)}
        if op == "query" and item.keys() == {"op", "sql"} and isinstance(item["sql"], str) and item["sql"].strip():
            entry = Entry("run_query", item["sql"], "terminal", phi=gateway.phi is not None)
            result = gateway.query(item["sql"], entry.tool, client=entry.client, entry=entry)
            notes = [STORED_TEXT_NOTE] if entry.stored_text else []
            notes.extend(gateway.result_notes(entry, result))
            return dict(ok=True, inspection=entry.inspection, columns=result.columns, rows=result.rows, truncated=result.truncated,
                        hidden_groups=result.hidden_groups, bytes_scanned=result.bytes_scanned, notes=notes)
    except GatewayError as exc:
        code = exc.reason or ("catalog" if op == "catalog" else "query")
        step = {
            "output-inspection": "Ask the owner to review protection before retrying.",
            "read-only": "Submit one SELECT.",
            "small-domain": "Only query the combined other group if that answers the question.",
            "catalog-changed": "Reconnect to reload the authorized catalog.",
            "catalog": "Restart catalog retrieval without an offset or version.",
        }.get(code, "Check the authorized catalog and the refusal before retrying.")
        return _error(code, str(exc), step)
    return _error("request", "Invalid operation or arguments.", 'Send {"op":"catalog"} or {"op":"query","sql":"SELECT 1"}.')


def run(argv, stdin, stdout):
    from .cli import _add_gateway_options, _close, apply_source, build_gateway, run_check

    def send(reply, gateway=None):
        print(json.dumps(_value(reply), separators=(",", ":"), allow_nan=False), file=stdout, flush=True)
        if gateway is not None and gateway.phi:
            gateway.show_stand_ins(set(shown_tokens(reply)))
        return 0 if reply["ok"] else 1

    parser = Parser(
        prog="pseudogate agent", allow_abbrev=False,
        description="JSON terminal access. Use init for a host launch plan, doctor to check settings, "
                    "catalog to retrieve all fields, protection for policy counts or query to submit one SELECT on stdin.",
        epilog='Session gives the catalog first. Send one JSON line per request, for example '
               '{"op":"query","sql":"SELECT 1"} or {"op":"catalog","version":"V","offset":N}. '
               'Use next for N until it is null. Close stdin to finish.',
    )
    parser.add_argument("action", choices=["init", "doctor", "catalog", "protection", "query", "session"])
    _add_gateway_options(parser)
    try:
        args = parser.parse_args(argv)
        if args.action == "init" and argv not in (["init"], ["init", "--demo"],
                                                 ["init", "--demo", "shop"], ["init", "--demo", "clinic"]):
            send(_error("usage", "Init uses host settings or the demo.",
                        "Use agent doctor with source options to check a specific connection."))
            return 2
    except ValueError:
        send(_error("usage", "Invalid arguments.", "Run pseudogate agent --help."))
        return 2

    level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if args.action == "init":
            from .source import from_args

            source = from_args(args, os.environ)
            demo = source is None or source.kind == "demo"
            options = ["--demo", source.target if source else "shop"] if demo else []
            return send(dict(ok=True, version=__version__, configured=source is not None,
                             source=source.kind if source else None,
                             mcp={"command": "pseudogate", "args": options},
                             requires=[] if demo else ["PSEUDOGATE_SOURCE"],
                             verify=["pseudogate", "agent", "doctor", *options],
                             next="Use host-managed settings for real sources. Keep the same owner config for every command."))
        with tempfile.TemporaryDirectory(prefix="pseudogate-agent-") as folder:
            if args.action == "doctor":
                report = run_check(args, os.environ, Path.cwd(), Path.home(), demo_folder=Path(folder))
                # Avoid source URLs, absolute paths, key-store names and raw driver diagnostics.
                problems = sorted({line.item for line in report.lines if line.status == "problem"})
                warnings = sorted({line.item for line in report.lines if line.status not in ("ok", "problem")})
                steps = {
                    "source": "Have the owner set PSEUDOGATE_SOURCE in the host, or use --demo.",
                    "database": "Ask the owner to verify the file, grants and connection settings.",
                    "tables": "Check the selected schema and access grants.",
                    "credentials": "Keep database files and credentials outside the agent workspace.",
                    "config": "Ask the owner to check the configuration with pseudogate check --json.",
                    "audit": "Have the owner check audit log permissions.",
                }
                return send(dict(ok=report.ready, version=__version__, problems=problems, warnings=warnings,
                                 next=[steps.get(code, "Run pseudogate check --json in the owner's terminal.")
                                       for code in problems] or ["Run pseudogate agent session with the same options."]))
            if apply_source(args, os.environ) is None:
                return send(_error("no-source", "No database configured.",
                                   "Ask the owner to configure PSEUDOGATE_SOURCE in the host or use --demo."))
            gateway = build_gateway(args, value_hints=False, demo_folder=Path(folder))
            try:
                if args.action == "protection":
                    return send(request(gateway, {"op": "protection"}))
                if args.action == "query":
                    sql = stdin.read()
                    if not sql.strip():
                        return send(_error("empty-sql", "Query reads one SELECT as plain SQL on stdin.",
                                           "Pipe SQL to pseudogate agent query. Use session for JSON lines."))
                    return send(request(gateway, dict(op="query", sql=sql)))
                first = request(gateway, dict(op="catalog"))
                if not first["ok"]:
                    return send(first)
                if args.action == "catalog":
                    pages = [first["catalog"]]
                    while pages[-1]["next"] is not None:
                        more = request(gateway, dict(op="catalog", offset=pages[-1]["next"], version=pages[0]["version"]))
                        if not more["ok"]:
                            return send(more)
                        pages.append(more["catalog"])
                    return send(dict(ok=True, catalog=discovery._assemble(pages)))
                send(first)
                cached = first["catalog"]
                for line in stdin:
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        item = None
                    reply = request(gateway, item)
                    if "catalog" in reply:
                        current = reply["catalog"]
                        if (current.get("complete") and cached.get("complete")
                                and item.get("version") == cached["version"] and item.get("offset", 0) == 0):
                            reply = {"ok": True, "update": discovery.catalog_update(cached, current)}
                        if current.get("complete"):
                            cached = current
                    send(reply, gateway)
                return 0
            finally:
                _close(gateway, drain_workers=True)
    except Exception:
        return send(_error("startup", "Could not complete the operation.",
                           "Run pseudogate check --json with the same source options in the owner's terminal."))
    finally:
        logging.disable(level)
