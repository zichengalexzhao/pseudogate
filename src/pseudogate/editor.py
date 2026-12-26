"""Version 1 of the trusted editor's gateway interface. Not a Python sandbox."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal, TypedDict

from . import cli as _cli
from .connection import ConnectionNameError as _ConnectionNameError
from .gateway import Gateway as _Gateway
from .gateway import GatewayError as _GatewayError
from .server import _editor_tool_specs

__all__ = ["API_VERSION", "CAPABILITIES", "EditorGateway", "EditorStartupError", "ToolReply", "open_gateway"]

API_VERSION = 1
CAPABILITIES = ("mcp_tools", "structured_refusals")
_CALLS = {
    "list_tables": _Gateway.list_tables,
    "schema": _Gateway.schema,
    "describe_table": _Gateway.describe_table,
    "run_query": _Gateway.run_query,
}
_logger = logging.getLogger("pseudogate")


class _Success(TypedDict):
    ok: Literal[True]
    text: str


class _Refusal(TypedDict):
    ok: Literal[False]
    reason: str | None
    message: str


ToolReply = _Success | _Refusal


class EditorStartupError(RuntimeError):
    """The configured gateway could not start. No direct connection should be tried."""


class EditorGateway:
    """Only sanitized MCP replies and tool definitions are public on this handle."""

    def __init__(self, gateway: _Gateway):
        self.__gateway: _Gateway | None = gateway

    async def tool_specs(self) -> list[dict]:
        """The JSON tool definitions from the same server that supplies MCP tools/list."""
        if self.__gateway is None:
            raise RuntimeError("The editor gateway is closed.")
        return _editor_tool_specs(self.__gateway)

    def list_tables(self) -> ToolReply:
        return self._call("list_tables")

    def schema(self) -> ToolReply:
        return self._call("schema")

    def describe_table(self, table: str) -> ToolReply:
        return self._call("describe_table", table)

    def run_query(self, sql: str) -> ToolReply:
        return self._call("run_query", sql)

    def _call(self, tool: str, *args: str) -> ToolReply:
        if self.__gateway is None:
            return {"ok": False, "reason": None, "message": "The editor gateway is closed."}
        try:
            return {"ok": True, "text": _CALLS[tool](self.__gateway, *args)}
        except _GatewayError as error:
            try:
                message = self.__gateway._checked(str(error))
            except _GatewayError as withheld:
                return {"ok": False, "reason": None, "message": str(withheld)}
            return {"ok": False, "reason": error.reason, "message": message}
        except Exception as error:
            # Unexpected engine or driver errors can include SQL or credentials.
            _logger.error("editor tool %s failed: %s", tool, type(error).__name__)
            return {"ok": False, "reason": None, "message": "The gateway could not complete this tool call."}

    def _close(self) -> None:
        gateway, self.__gateway = self.__gateway, None
        if gateway is not None:
            _cli._close(gateway, drain_workers=True)


@contextmanager
def open_gateway(*, config: str | Path | None = None) -> Iterator[EditorGateway]:
    """Open the configured gateway without starting an MCP transport."""
    args = _cli.parse_args([])
    if config is not None:
        args.config = str(config)
    try:
        source = _cli.apply_source(args, os.environ)
    except _ConnectionNameError:
        raise EditorStartupError("Set PSEUDOGATE_CONNECTION to a valid connection name or leave it unset.") from None
    except ValueError:
        raise EditorStartupError("Set PSEUDOGATE_SOURCE to a source pseudogate reads.") from None
    if source is None:
        raise EditorStartupError("No database is configured. Set PSEUDOGATE_SOURCE before starting the editor.")
    with ExitStack() as stack:
        try:
            demo_folder = None
            if args.demo:
                demo_folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="pseudogate-editor-demo-")))
            gateway = _cli.build_gateway(args, demo_folder=demo_folder)
        except Exception as error:
            _logger.error("editor gateway startup failed: %s", type(error).__name__)
            raise EditorStartupError("The configured gateway could not start. Run pseudogate check in your terminal.") from None
        editor = EditorGateway(gateway)
        stack.callback(editor._close)
        _cli._serving(gateway)
        yield editor
