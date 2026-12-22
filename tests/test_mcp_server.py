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


def serve(errlog: Path, calls: list[tuple[str, dict]], demo: str = "shop", seen: dict | None = None):
    """Start `python -m pseudogate --demo`, list its tools and make the calls in one session.

    ``seen``, when given, receives the instructions the server sent when the session opened.
    """

    async def session():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "pseudogate", "--demo", demo], env={"PSEUDOGATE_TOKEN_KEY": TEST_KEY}
        )
        with errlog.open("a", encoding="utf-8") as log:
            async with Client(stdio_client(params, errlog=log)) as client:
                if seen is not None:
                    seen["instructions"] = client.instructions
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


def test_clinic_in_phi_mode_tells_the_agent_stand_ins_are_not_real(tmp_path):
    # Intent: in PHI mode the agent is told which columns hold made-up stand-ins, so it does
    # not act on them as real, and neither the client nor the server log sees a source value.
    errlog, seen = tmp_path / "server.log", {}
    tools, (listing, described, rows) = serve(
        errlog,
        [
            ("list_tables", {}),
            ("describe_table", {"table": "patients"}),
            ("run_query", {"sql": "SELECT full_name, mrn, ssn, phone, email, birth_date, zip FROM patients"}),
        ],
        demo="clinic",
        seen=seen,
    )
    descriptions = {tool.name: tool.description for tool in tools}
    shown = "\n".join(text_of(result) for result in (listing, described, rows)) + errlog.read_text(encoding="utf-8")

    assert "made-up stand-ins" in seen["instructions"] and "never contact, look up or act on them as real" in seen["instructions"]
    assert "PHI mode" in descriptions["list_tables"] and "PHI mode" in descriptions["run_query"]
    assert "made-up stand-ins: id (KEY), mrn (MRN)" in text_of(listing) and "never act on them as real" in text_of(listing)
    assert "| mrn | VARCHAR | made-up MRN stand-in, not the real value |" in text_of(described)
    assert len(table_rows(text_of(rows))) == 8
    # Typed from src/pseudogate/demo/clinic.sql: a source value of each identifier column read.
    assert [v for v in ("Zephyrine Quillfeather", "CLN-48213", "666-01-4821", "(503) 555-0142", "zephyrine.q@example.org", "1931-05-09", "97405") if v in shown] == []
