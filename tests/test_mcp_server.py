"""The real MCP server over stdio, started the way an agent's config line starts it.

Intent: the gateway as an MCP client sees it. The
server offers three read-only tools; one customer keeps one token across calls and
restarts; refusals reach the agent as tool errors; nothing the client receives and
nothing the server writes to its log holds a raw demo value or the token key.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token, table_rows
from mcp import Client, StdioServerParameters, stdio_client

from pseudogate.tokens import TokenKey

TOP_EMAIL_SQL = f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}"
TOP_CUSTOMERS_SQL = (
    "SELECT c.email, count(*) AS n_orders FROM customers c JOIN orders o ON o.customer_id = c.id "
    "GROUP BY 1 ORDER BY 2 DESC LIMIT 3"
)


def serve(errlog: Path, calls: list[tuple[str, dict]]):
    """Start `python -m pseudogate --demo`, list its tools and make the calls in one session."""

    async def session():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "pseudogate", "--demo"], env={"PSEUDOGATE_TOKEN_KEY": TEST_KEY}
        )
        with errlog.open("a", encoding="utf-8") as log:
            async with Client(stdio_client(params, errlog=log)) as client:
                tools = (await client.list_tools()).tools
                # A started server checks values in the background and refuses queries on a
                # table until it is checked; an agent retries, and so does this client.
                for _ in range(120):
                    listing = await client.call_tool("list_tables", {})
                    if "still checking" not in "\n".join(part.text for part in listing.content):
                        break
                    await anyio.sleep(0.5)
                results = [await client.call_tool(name, arguments) for name, arguments in calls]
        return tools, results

    return anyio.run(session)


def text_of(result) -> str:
    return "\n".join(part.text for part in result.content)


def test_server_offers_three_read_only_tools(tmp_path):
    tools, _ = serve(tmp_path / "server.log", [])
    assert sorted(tool.name for tool in tools) == ["describe_table", "list_tables", "run_query"]
    assert all(tool.annotations.read_only_hint for tool in tools)


def test_agent_session_sees_only_tokens(tmp_path, raw_personal_values):
    errlog = tmp_path / "server.log"
    _, first = serve(
        errlog,
        [
            ("list_tables", {}),
            ("describe_table", {"table": "customers"}),
            ("run_query", {"sql": TOP_CUSTOMERS_SQL}),
            ("run_query", {"sql": TOP_EMAIL_SQL}),
            ("run_query", {"sql": "SELECT id FROM customers WHERE email = 'a@b.com'"}),
            ("run_query", {"sql": "DELETE FROM orders"}),
        ],
    )
    _, restarted = serve(errlog, [("run_query", {"sql": TOP_EMAIL_SQL})])
    listing, described, top, by_id, typed_filter, write = first
    token = expected_token("EMAIL", TOP_CUSTOMER["email"])

    assert "tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE)" in text_of(listing)
    assert "Sample rows (personal columns already tokenized):" in text_of(described)
    assert table_rows(text_of(top))[0] == [token, str(TOP_CUSTOMER["orders"])]
    assert table_rows(text_of(by_id)) == table_rows(text_of(restarted[0])) == [[token]]
    assert typed_filter.is_error and "email comes back as a token" in text_of(typed_filter)
    assert write.is_error and "read-only" in text_of(write)

    seen = "\n".join(text_of(result) for result in first + restarted) + errlog.read_text(encoding="utf-8")
    assert "run_query ok rows=3" in seen, "the server log was not captured"
    assert not [value for value in raw_personal_values if value in seen]
    assert not TokenKey(TEST_KEY.encode()).appears_in(seen)
