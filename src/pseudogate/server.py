"""The MCP server: three read-only tools over a Gateway."""

from __future__ import annotations

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .gateway import Gateway, GatewayError

INSTRUCTIONS = """\
pseudogate gives read-only SQL access to a database. Personal columns (names, emails,
phones, dates of birth, IDs) come back as tokens such as EMAIL_0123456789abcdef.
A token is the same every time for the same value, so you can join, group by,
count (COUNT(DISTINCT email) is the real number) and follow one person across
queries by filtering on a token you saw. You cannot see or filter by real values.
Start with list_tables, then describe_table, then run_query.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def build_server(gateway: Gateway) -> MCPServer:
    # MCP SDK 2.3 (the last release for Python 3.10) rejects log_level=None. Its own
    # logging.basicConfig call does nothing once cli.main has configured logging.
    server = MCPServer(name="pseudogate", instructions=INSTRUCTIONS, log_level="WARNING")

    @server.tool(annotations=READ_ONLY)
    def list_tables() -> str:
        """List the tables you can read, their descriptions, and which columns come back as tokens."""
        return _call(gateway.list_tables)

    @server.tool(annotations=READ_ONLY)
    def describe_table(table: str, ctx: Context) -> str:
        """Show a table's columns, types, descriptions and a few sample rows with personal columns tokenized.

        table: a name from list_tables, such as main.customers.
        """
        return _call(gateway.describe_table, table, _client_name(ctx))

    @server.tool(annotations=READ_ONLY)
    def run_query(sql: str, ctx: Context) -> str:
        """Run one read-only SELECT query and return a short table.

        Personal columns come back as tokens. Results are cut at the row cap, with a note.
        A filter that compares a personal column with a typed value is refused; filter on a
        token from an earlier result instead.
        """
        return _call(gateway.run_query, sql, _client_name(ctx))

    return server


def _client_name(ctx: Context) -> str | None:
    """The name the MCP client gave when it connected, such as claude-code, or None."""
    params = ctx.session.client_params
    return params.client_info.name if params else None


def _call(method, *args) -> str:
    try:
        return method(*args)
    except GatewayError as error:
        raise ToolError(str(error)) from None
