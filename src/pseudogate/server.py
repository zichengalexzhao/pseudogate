"""The MCP server: three read-only tools over a Gateway, over stdio or Streamable HTTP."""

from __future__ import annotations

from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .gateway import Gateway, GatewayError
from .oauth import TokenChecker, caller

INSTRUCTIONS = """\
pseudogate gives read-only SQL access to a database. Personal columns (names, emails,
phones, dates of birth, IDs) come back as tokens such as EMAIL_0123456789abcdef.
A token is the same every time for the same value, so you can join, group by,
count (COUNT(DISTINCT email) is the real number) and follow one person across
queries by filtering on a token you saw. You cannot see or filter by real values.
Start with list_tables, then describe_table, then run_query.
"""

MCP_PATH = "/mcp"
TITLES = {"list_tables": "List tables", "describe_table": "Describe a table", "run_query": "Run a read-only query"}


def _read_only(tool: str) -> ToolAnnotations:
    # openWorldHint is false: the tools reach only the database pseudogate serves.
    return ToolAnnotations(
        title=TITLES[tool], readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )


def build_server(gateway: Gateway, checker: TokenChecker | None = None) -> MCPServer:
    """The MCP server; with ``checker``, every HTTP request needs a valid access token."""
    auth = None
    if checker is not None:
        sign_in = checker.sign_in
        auth = AuthSettings(
            issuer_url=sign_in.issuer,
            resource_server_url=sign_in.public_url,
            required_scopes=list(sign_in.scopes) or None,
            # The checker compares the token's audience with sign_in.audience itself, which
            # may differ from the public URL.
            validate_token_resource=False,
        )
    # MCP SDK 2.3 (the last release for Python 3.10) rejects log_level=None. Its own
    # logging.basicConfig call does nothing once cli.main has configured logging.
    server = MCPServer(
        name="pseudogate", instructions=INSTRUCTIONS, log_level="WARNING", auth=auth, token_verifier=checker
    )

    @server.tool(title=TITLES["list_tables"], annotations=_read_only("list_tables"))
    def list_tables() -> str:
        """List the tables you can read, their descriptions, and which columns come back as tokens."""
        return _call(gateway.list_tables)

    @server.tool(title=TITLES["describe_table"], annotations=_read_only("describe_table"))
    def describe_table(table: str, ctx: Context) -> str:
        """Show a table's columns, types, descriptions and a few sample rows with personal columns tokenized.

        table: a name from list_tables, such as main.customers.
        """
        return _call(gateway.describe_table, table, _client_name(ctx), _caller())

    @server.tool(title=TITLES["run_query"], annotations=_read_only("run_query"))
    def run_query(sql: str, ctx: Context) -> str:
        """Run one read-only SELECT query and return a short table.

        Personal columns come back as tokens. Results are cut at the row cap, with a note.
        A filter that compares a personal column with a typed value is refused; filter on a
        token from an earlier result instead.
        """
        return _call(gateway.run_query, sql, _client_name(ctx), _caller())

    return server


def http_app(gateway: Gateway, checker: TokenChecker, host: str):
    """The Starlette app `serve-http` runs: MCP at /mcp, and the protected resource metadata
    (RFC 9728) that tells a client which identity provider to sign in with."""
    public = urlsplit(checker.sign_in.public_url)
    # The Host header must name this server: the public host a reverse proxy passes on, or
    # this machine. Origin, which only browsers send, must be the public URL's.
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public.netloc, f"{public.hostname}:*", "127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=[f"{public.scheme}://{public.netloc}"],
    )
    server = build_server(gateway, checker)
    # JSON answers rather than event streams: the tools send nothing while they run, and a
    # reverse proxy needs no streaming settings for plain responses.
    return server.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, transport_security=security, host=host
    )


def _client_name(ctx: Context) -> str | None:
    """The name the MCP client gave when it connected, such as claude-code, or None."""
    params = ctx.session.client_params
    return params.client_info.name if params else None


def _caller() -> dict | None:
    """Who signed in for this request over HTTP, or None over stdio."""
    token = get_access_token()
    return caller(token) if token is not None else None


def _call(method, *args) -> str:
    try:
        return method(*args)
    except GatewayError as error:
        raise ToolError(str(error)) from None
