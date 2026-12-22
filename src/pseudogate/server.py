"""The MCP server: three read-only tools over stdio or Streamable HTTP.

With no Gateway, every tool answers that no database is set, or why the one set could not
be served.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import __version__
from .gateway import Gateway, GatewayError
from .oauth import TokenChecker, caller
from .rewrite import DIALECT_NAMES
from .source import NO_DATABASE, not_serving
from .tokens import RANDOM_KEY_NOTE

WEBSITE = "https://github.com/zichengalexzhao/pseudogate"
# Codex's MCP guide asks servers to make the first 512 characters of their instructions stand
# alone, as that is the guidance it has when deciding how to use a server, and Claude Code cuts
# instructions at 2,048. So the start alone says what the server is, when to use it, what never
# to do, and what to tell the user.
SELF_CONTAINED_CHARS = 512

RULES = (
    "Personal data comes back as tokens such as EMAIL_0123456789abcdef. "
    "Use these tools for questions about this database. Never open it another way (connection string, file, "
    "CLI or script) for raw values; if a task needs them, tell the user instead. "
    'You can tell the user: "I query this database through pseudogate, so I see personal data only as tokens."'
)
USAGE = """\
Personal columns (names, emails, phones, dates of birth, IDs) and personal data found
inside text come back as tokens. A token is the same every time for the same value,
so you can join, group by, count (COUNT(DISTINCT email) is the real number) and follow
one person across queries by filtering on a token you saw. You cannot see or filter by
real values. Start with list_tables, then describe_table, then run_query.
"""

MCP_PATH = "/mcp"
TITLES = {"list_tables": "List tables", "describe_table": "Describe a table", "run_query": "Run a read-only query"}

PHI_RULES = (
    "Identifiers come back as made-up stand-ins: never contact, look up or act on them as real people. "
    "Use these tools for questions about this database. Never open it another way (connection string, file, "
    "CLI or script) for raw values; if a task needs them, tell the user instead. "
    'You can tell the user: "I query this database through pseudogate in PHI mode, so I see stand-ins for the '
    'identifiers it finds."'
)
PHI_USAGE = """\
Identifier columns (names, record numbers, phones, emails, addresses on the web, device and
vehicle numbers, keys) hold stand-ins drawn at random for this server run: realistic names,
phones in 555-0100 to 555-0199, emails under example.com. The same real value gets the
same stand-in all run, so you can join, group by, count (COUNT(DISTINCT mrn) is the
real number) and compare with = or IN to a stand-in you were shown. Nothing else runs
on those columns. Dates come back as years, ZIP codes as 3 digits, and place, picture
and text columns are removed or withheld. Start with list_tables, then describe_table,
then run_query.
"""

PHI_LIST_TABLES = "List the tables you can read, their descriptions, and what each column comes back as in PHI mode."

PHI_DESCRIBE_TABLE = """Show a table's columns, what each comes back as in PHI mode, and a few sample rows with those changes applied.

table: a name from list_tables, such as main.patients.
"""

PHI_RUN_QUERY = """Run one read-only SELECT query and return a short table.

PHI mode is on: identifier columns come back as made-up stand-ins and can only be selected,
compared with = or IN, joined, grouped and counted. Dates come back as years. Results are cut
at the row cap, with a note.
"""


def _read_only(tool: str) -> ToolAnnotations:
    # openWorldHint is false: the tools reach only the database pseudogate serves.
    return ToolAnnotations(
        title=TITLES[tool], readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )


def instructions(
    dialect: str | None, *, demo: str | None = None, phi: bool = False, failed: bool = False, random_key: bool = False
) -> str:
    """The server instructions for a database of this dialect, a demo (shop or clinic), or no database (None).

    ``failed`` means a database is set but could not be served; it takes the place of the others.
    ``random_key`` says PSEUDOGATE_TOKEN_KEY is unset, so tokens last only until a restart.
    """
    mode = " in PHI mode" if phi else ""
    if failed:
        opening = (
            "pseudogate gives read-only SQL access to a database, but could not start serving the one set: "
            "each tool says why and how to fix it. Tell the user."
        )
    elif demo:
        opening = f"pseudogate gives read-only SQL access to its demo {demo} on DuckDB{mode}. The data is made up."
    elif dialect:
        opening = f"pseudogate gives read-only SQL access to a {DIALECT_NAMES[dialect]} database{mode}."
    else:
        opening = (
            "pseudogate gives read-only SQL access to a database, but none is set yet. Ask the user to "
            "set it in this server's settings, never in chat."
        )
    rules, usage = (PHI_RULES, PHI_USAGE) if phi else (RULES, USAGE)
    text = f"{opening} {rules}\n\n{usage}"
    if random_key and not phi:
        # PHI mode's usage text already says its stand-ins are drawn for this server run.
        text += f"\n{RANDOM_KEY_NOTE}\n"
    return text


def build_server(
    gateway: Gateway | None, checker: TokenChecker | None = None, *, demo: str | None = None, failure: str | None = None
) -> MCPServer:
    """The MCP server over ``gateway``. With None, every tool answers with ``failure``, the startup
    line saying why the database set could not be served, or else that no database is set.

    With ``checker``, every HTTP request needs a valid access token.
    """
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
    phi = gateway is not None and gateway.phi is not None
    random_key = gateway is not None and gateway.random_key
    unavailable = NO_DATABASE if failure is None else not_serving(failure)
    server = MCPServer(
        name="pseudogate",
        instructions=instructions(
            gateway.catalog.dialect if gateway else None,
            demo=demo,
            phi=phi,
            failed=failure is not None,
            random_key=random_key,
        ),
        version=__version__,
        website_url=WEBSITE,
        log_level="WARNING",
        auth=auth,
        token_verifier=checker,
    )

    @server.tool(
        title=TITLES["list_tables"], annotations=_read_only("list_tables"), description=PHI_LIST_TABLES if phi else None
    )
    def list_tables() -> str:
        """List the tables you can read, their descriptions, and which columns come back as tokens."""
        return _call(gateway, unavailable, "list_tables")

    @server.tool(
        title=TITLES["describe_table"],
        annotations=_read_only("describe_table"),
        description=PHI_DESCRIBE_TABLE if phi else None,
    )
    def describe_table(table: str, ctx: Context) -> str:
        """Show a table's columns, types, descriptions and a few sample rows with personal columns tokenized.

        table: a name from list_tables, such as main.customers.
        """
        return _call(gateway, unavailable, "describe_table", table, _client_name(ctx), _caller())

    @server.tool(
        title=TITLES["run_query"], annotations=_read_only("run_query"), description=PHI_RUN_QUERY if phi else None
    )
    def run_query(sql: str, ctx: Context) -> str:
        """Run one read-only SELECT query and return a short table.

        Personal columns come back as tokens. Results are cut at the row cap, with a note.
        A filter that compares a personal column with a typed value is refused; filter on a
        token from an earlier result instead.
        """
        return _call(gateway, unavailable, "run_query", sql, _client_name(ctx), _caller())

    return server


def http_app(gateway: Gateway, checker: TokenChecker, host: str, *, demo: str | None = None):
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
    server = build_server(gateway, checker, demo=demo)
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


def _call(gateway: Gateway | None, unavailable: str, tool: str, *args) -> str:
    if gateway is None:
        raise ToolError(unavailable)
    try:
        return getattr(gateway, tool)(*args)
    except GatewayError as error:
        raise ToolError(str(error)) from None
