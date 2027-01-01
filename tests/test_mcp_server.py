"""The real MCP server over stdio and the in-process SDK client.

Intent: the gateway as an MCP client sees it. The
server offers four read-only tools; one customer keeps one token across calls and
restarts; refusals reach the agent as tool errors; nothing the client receives and
nothing the server writes to its log holds a raw demo value or the token key. From the
agent-ready plan: with no database set the server still starts and every tool says to
ask the user to set one in the server's settings, never in chat; the first 512
characters of the instructions say when to use the tools, never to open the database
another way, and what to tell the user, and under --demo that the data is made up; the
server names its version and website, and each tool has a title. From the first-use
research: with PSEUDOGATE_TOKEN_KEY unset, the instructions and list_tables say tokens
change on restart. From the tool-definitions plan: every tool parameter has a description
in its input schema, in normal mode, PHI mode and with no database (Glama's tool scoring
found 0% of them described), and run_query's description names the row cap the server
enforces. From a reported leak: a column found by its values to hold personal data inside
text gives an agent no raw value through run_query, on DuckDB and on Postgres, and, from the
plan's MySQL proof part, on MySQL and MariaDB. From the content protection plan's safe delivery
part: after a late detector failure, the Gateway and MCP withhold the whole result and keep the
raw value out of the reply and both logs. A protected native JSON document is cleaned before
clipping or paging, and either cell withholding notice survives a page.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace

import anyio
import duckdb
import pytest
from conftest import DETECTED_FILE, TEST_KEY, TOP_CUSTOMER, expected_token, leaked_values, table_rows
from mcp import Client, StdioServerParameters, stdio_client
from test_free_text import KENJI_NOTE, MYSQL_RAW_TEXT_QUERIES, NOTE_RAW, RAW_TEXT_QUERIES

from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.demo import DEMO_CONFIG
from pseudogate.freetext import MAX_CELL_CHARS, Detector
from pseudogate.gateway import GatewayError
from pseudogate.server import SELF_CONTAINED_CHARS, build_server, instructions
from pseudogate.tokens import TokenKey

TOP_EMAIL_SQL = f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}"
TOP_CUSTOMERS_SQL = (
    "SELECT c.email, count(*) AS n_orders FROM customers c JOIN orders o ON o.customer_id = c.id "
    "GROUP BY 1 ORDER BY 2 DESC LIMIT 3"
)


@dataclass
class Session:
    tools: list
    results: list
    server_info: object
    instructions: str | None


def connect(errlog: Path, args: list[str], calls: list[tuple[str, dict]], env: dict | None = None) -> Session:
    """Start `python -m pseudogate ARGS`, list its tools and make the calls in one session.

    ``env`` replaces the test token key; the server also gets the MCP client's short list of
    inherited variables, such as PATH and HOME.
    """

    async def session():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "pseudogate", *args],
            env={"PSEUDOGATE_TOKEN_KEY": TEST_KEY} if env is None else env,
        )
        with errlog.open("a", encoding="utf-8") as log:
            async with Client(stdio_client(params, errlog=log)) as client:
                tools = (await client.list_tools()).tools
                # A started server checks values in the background; a query on a table not
                # checked yet waits for it, and is refused if that takes too long. This client
                # waits for the whole scan, so each call sees every table checked.
                for _ in range(120):
                    listing = await client.call_tool("list_tables", {})
                    if "still checking" not in "\n".join(part.text for part in listing.content):
                        break
                    await anyio.sleep(0.5)
                results = [await client.call_tool(name, arguments) for name, arguments in calls]
                return Session(tools, results, client.server_info, client.instructions)

    return anyio.run(session)


def serve(errlog: Path, calls: list[tuple[str, dict]]):
    """The demo server's tools and the results of the calls."""
    session = connect(errlog, ["--demo"], calls)
    return session.tools, session.results


def text_of(result) -> str:
    return "\n".join(part.text for part in result.content)


def test_server_offers_four_read_only_tools(tmp_path):
    tools, _ = serve(tmp_path / "server.log", [])
    assert sorted(tool.name for tool in tools) == ["describe_table", "list_tables", "run_query", "schema"]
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



def test_a_detected_text_column_gives_the_agent_no_raw_value(tmp_path, shop_source, raw_personal_values):
    # The server process loads Presidio itself, so value detection finds support_notes.note
    # as on any server with the presidio extra installed.
    kind, source = shop_source
    env = {"PSEUDOGATE_TOKEN_KEY": TEST_KEY, "PSEUDOGATE_SOURCE": f"duckdb:{source}" if kind == "duckdb" else source}
    if kind == "mysql":
        forms = MYSQL_RAW_TEXT_QUERIES
    else:
        forms = {name: forms[-1] if kind == "postgres" else forms[0] for name, forms in RAW_TEXT_QUERIES.items()}
    errlog = tmp_path / "server.log"
    session = connect(
        errlog,
        ["--config", str(DEMO_CONFIG), "--detected-file", str(DETECTED_FILE[0])],
        [("list_tables", {})]
        + [("run_query", {"sql": sql}) for sql in forms.values()]
        + [("run_query", {"sql": "SELECT substr(note, 80, 12) AS e1, substr(note, 92, 12) AS e2 FROM support_notes WHERE id = 1"})],
        env=env,
    )
    listing, *refused, pieces = session.results

    assert "note (detected by values)" in text_of(listing)
    assert {name: result.is_error for name, result in zip(forms, refused)} == dict.fromkeys(forms, True)
    assert table_rows(text_of(pieces)) == [[KENJI_NOTE[79:91].strip(), KENJI_NOTE[91:103].strip()]]
    seen = "\n".join(text_of(result) for result in session.results) + errlog.read_text(encoding="utf-8")
    assert "run_query refused reason=free-text" in seen, "the server log was not captured"
    assert not leaked_values(raw_personal_values + NOTE_RAW, seen)


SHIPMENT_CANARY = "Maris Thistlewick"


class ShipmentAnalyzer:
    def __init__(self, *target_notes: str, fail: bool = False):
        self.target_notes = target_notes
        self.fail = fail
        self.seen: list[str] = []

    def analyze(self, *, text, **_):
        self.seen.append(text)
        # A container with the same canary is not an analyzer hit; only the decoded note is.
        if text not in self.target_notes:
            return []
        if self.fail:
            raise ValueError(f"Could not analyze the delivery note: {text}")
        start = text.index(SHIPMENT_CANARY)
        return [SimpleNamespace(entity_type="PERSON", start=start, end=start + len(SHIPMENT_CANARY))]


def shipment_documents(tmp_path, *documents):
    db = tmp_path / "shipments.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE shipments (parcel_no INTEGER, details JSON)")
        con.executemany("INSERT INTO shipments VALUES (?, ?)", list(enumerate(documents, 1)))
    return db


@pytest.fixture
def open_shipment_gateway(tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\nclean_free_text: true\nvalue_hints: false\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    @contextmanager
    def open_gateway(db, analyzer, *, audit=None):
        # Each query variant gets a fresh cleaner so a cached span cannot bypass the failure seam.
        monkeypatch.setattr("pseudogate.cli.Detector", lambda: Detector(analyzer))
        args = ["--duckdb", str(db), "--config", str(config)]
        if audit is not None:
            args += ["--audit-log", str(audit)]
        gateway = build_gateway(parse_args(args))
        try:
            yield gateway
        finally:
            _close(gateway, drain_workers=True)

    return open_gateway


@pytest.mark.parametrize("boundary", ["gateway", "mcp"])
def test_late_nested_detector_error_withholds_the_whole_reply(boundary, tmp_path, open_shipment_gateway, caplog):
    first_note = "Parcel left with the neighbour."
    first = {"note": first_note}
    target_note = f"Collect for {SHIPMENT_CANARY}."

    def pickup(note):
        return {"parcels": [{"events": [{"payload": ["Please hold the parcel", note]}]}]}

    db = shipment_documents(tmp_path, json.dumps(first), json.dumps(pickup(target_note)))
    sql = "SELECT details FROM shipments ORDER BY parcel_no"
    audit = tmp_path / "audit.jsonl"
    safe = (
        "The result was withheld because pseudogate could not clean the free text in it. "
        "Select fewer text columns, or ask the person running pseudogate to check it."
    )

    async def call(gateway):
        async with Client(build_server(gateway)) as client:
            return await client.call_tool("run_query", {"sql": sql})

    with caplog.at_level(logging.INFO):
        with open_shipment_gateway(db, ShipmentAnalyzer(target_note), audit=audit) as gateway:
            if boundary == "mcp":
                control = anyio.run(call, gateway)
                assert not control.is_error
                assert SHIPMENT_CANARY not in control.model_dump_json()
                reply = text_of(control)
            else:
                reply = gateway.run_query(sql)
        protected_note = target_note.replace(SHIPMENT_CANARY, expected_token("PERSON", SHIPMENT_CANARY))
        assert [json.loads(cell) for (cell,) in table_rows(reply)] == [first, pickup(protected_note)]
        assert SHIPMENT_CANARY not in reply

        broken = ShipmentAnalyzer(target_note, fail=True)
        with open_shipment_gateway(db, broken, audit=audit) as gateway:
            if boundary == "mcp":
                failure = anyio.run(call, gateway)
                assert failure.is_error
                reply = text_of(failure)
                wire = failure.model_dump_json()
            else:
                with pytest.raises(GatewayError) as withheld:
                    gateway.run_query(sql)
                reply = wire = str(withheld.value)
        assert reply.removeprefix("Error executing tool run_query: ") == safe
        assert [text for text in broken.seen if text in (first_note, target_note)] == [first_note, target_note]
        assert first_note not in wire and "Please hold the parcel" not in wire
        assert SHIPMENT_CANARY not in wire
        assert "free-text cleaning failed error=DetectionError" in caplog.text
        assert SHIPMENT_CANARY not in caplog.text

    audit_text = audit.read_text(encoding="utf-8")
    assert SHIPMENT_CANARY not in audit_text
    entries = [json.loads(line) for line in audit_text.splitlines()]
    assert [(entry["tool"], entry["outcome"], entry["rows"]) for entry in entries] == [
        ("run_query", "ok", 2), ("run_query", "withheld", None),
    ]


def test_protected_native_json_is_clean_before_clipping_and_paging(tmp_path, open_shipment_gateway):
    history = "Parcel scanned at the depot. " * 7
    notes = [f"{SHIPMENT_CANARY} requested an update.", f"{history}Hold for {SHIPMENT_CANARY}."]
    document = json.dumps({"events": notes})
    db = shipment_documents(tmp_path, document)
    cleaned = document.replace(SHIPMENT_CANARY, expected_token("PERSON", SHIPMENT_CANARY))
    with open_shipment_gateway(db, ShipmentAnalyzer(*notes)) as gateway:
        whole = gateway.run_query("SELECT details FROM shipments")
        page = gateway.run_query("SELECT substr(details, 198, 200) AS page FROM shipments")

    assert table_rows(whole) == [[cleaned[:197] + "..."]]
    assert f"| {cleaned[197:397]} |" in page
    assert SHIPMENT_CANARY not in whole + page


def test_protected_native_json_keeps_distinct_cell_notices_in_pages(tmp_path, open_shipment_gateway):
    readable = '{"status": "Ready for pickup"}'
    # DuckDB accepts a trailing comma in native JSON; the result cleaner's parser does not.
    unreadable = f'{{"contact": "{SHIPMENT_CANARY}",}}'
    event = "Parcel scanned at the depot. "
    history = event * (MAX_CELL_CHARS // len(event) + 1)
    over_cap = json.dumps({"history": f"Hold for {SHIPMENT_CANARY}. {history}"})
    db = shipment_documents(tmp_path, readable, unreadable, over_cap)
    with open_shipment_gateway(db, ShipmentAnalyzer()) as gateway:
        whole = gateway.run_query("SELECT details FROM shipments ORDER BY parcel_no")
        pages = gateway.run_query("SELECT substr(details, 2, 8) AS page FROM shipments ORDER BY parcel_no")

    notices = ["[withheld: could not clean the native JSON document]", "[withheld: text too long to clean]"]
    assert [json.loads(cell) for (cell,) in table_rows(whole)] == [json.loads(readable), *notices]
    assert table_rows(pages) == [[readable[1:9]], *[[notice] for notice in notices]]
    assert SHIPMENT_CANARY not in whole + pages


def test_without_a_token_key_the_agent_is_told_tokens_change_on_restart(tmp_path):
    # From the first-use research: with PSEUDOGATE_TOKEN_KEY unset only the server's log said
    # tokens change on restart, and an agent never sees that log, so it could match a token
    # from an earlier session and get a wrong join with no error.
    errlog = tmp_path / "server.log"
    unkeyed = connect(errlog, ["--demo"], [("list_tables", {})], env={})
    keyed = connect(errlog, ["--demo"], [("list_tables", {})])
    note = (
        "PSEUDOGATE_TOKEN_KEY is not set, so tokens stay the same only until this server restarts: a token "
        "from an earlier session will not match the same value. If the user needs tokens that stay the "
        "same across restarts, they can set PSEUDOGATE_TOKEN_KEY in this server's settings, never in this chat."
    )
    assert note in unkeyed.instructions
    assert note in text_of(unkeyed.results[0])
    assert "PSEUDOGATE_TOKEN_KEY" not in keyed.instructions + text_of(keyed.results[0])


def test_with_a_fixed_key_the_agent_is_told_the_user_can_reveal_a_token(tmp_path):
    # Intent, from the plan's token lookup part: the person can see a token's value with
    # pseudogate reveal in their own terminal, so the agent gives them the command. Reveal
    # refuses without the key and in PHI mode, so there the fact is left out.
    errlog = tmp_path / "server.log"
    keyed = connect(errlog, ["--demo"], [])
    unkeyed = connect(errlog, ["--demo"], [], env={})
    clinic = connect(errlog, ["--demo", "clinic"], [])
    fact = (
        "The user can see the value behind a token by running pseudogate reveal TOKEN in their own terminal, "
        "with this server's settings; when they ask who a token is, give them that command. It refuses to run "
        "without a terminal, as in your shell tool."
    )
    assert fact in keyed.instructions
    assert "pseudogate reveal" not in unkeyed.instructions + clinic.instructions


def test_with_a_fixed_key_the_agent_is_told_the_user_can_get_the_token_for_a_value_they_know(tmp_path):
    # Intent, from the roadmap's item on finding the token for a value you know: a filter on an
    # email the user gave is refused, and the agent is told the user can get its token with
    # pseudogate token. That command refuses without the key and in PHI mode, so there the fact is
    # left out.
    errlog = tmp_path / "server.log"
    typed_filter = ("run_query", {"sql": f"SELECT id FROM customers WHERE email = '{TOP_CUSTOMER['email']}'"})
    keyed = connect(errlog, ["--demo"], [typed_filter])
    unkeyed = connect(errlog, ["--demo"], [typed_filter], env={})
    clinic = connect(errlog, ["--demo", "clinic"], [])
    assert (
        "The user can get the token for a value they already know by running pseudogate token KIND, such as "
        "pseudogate token EMAIL, in their own terminal."
    ) in keyed.instructions
    (refusal,) = keyed.results
    assert refusal.is_error
    assert text_of(refusal).endswith(
        " The user can get the token for a value they already know by running pseudogate token EMAIL in their "
        "own terminal."
    )
    (unkeyed_refusal,) = unkeyed.results
    assert unkeyed_refusal.is_error
    assert "pseudogate token" not in unkeyed.instructions + clinic.instructions + text_of(unkeyed_refusal)


def test_with_a_fixed_key_the_run_query_description_says_the_user_can_get_a_values_token(tmp_path):
    # Intent, from an agent bench on the demo shop: asked about a customer the user named by email,
    # agents gave up after reading run_query's description, before sending any query that would meet
    # the typed-filter refusal. So where pseudogate token works, the description says so too, beside
    # filtering on a token from an earlier result.
    errlog = tmp_path / "server.log"
    run_query = {
        name: next(tool.description for tool in connect(errlog, args, [], **options).tools if tool.name == "run_query")
        for name, args, options in [
            ("keyed", ["--demo"], {}),
            ("unkeyed", ["--demo"], {"env": {}}),
            ("clinic", ["--demo", "clinic"], {}),
        ]
    }
    assert (
        "so filter on a token from an earlier result, or the token the user gets for a value they already know by "
        "running pseudogate token KIND in their own terminal."
    ) in run_query["keyed"]
    assert "pseudogate token" not in run_query["unkeyed"] + run_query["clinic"]


def test_clinic_in_phi_mode_tells_the_agent_stand_ins_are_not_real(tmp_path):
    # Intent: in PHI mode the agent is told which columns hold made-up stand-ins, so it does
    # not act on them as real, and neither the client nor the server log sees a source value.
    errlog = tmp_path / "server.log"
    session = connect(
        errlog,
        ["--demo", "clinic"],
        [
            ("list_tables", {}),
            ("describe_table", {"table": "patients"}),
            ("run_query", {"sql": "SELECT full_name, mrn, ssn, phone, email, birth_date, zip FROM patients"}),
        ],
    )
    listing, described, rows = session.results
    descriptions = {tool.name: tool.description for tool in session.tools}
    shown = "\n".join(text_of(result) for result in (listing, described, rows)) + errlog.read_text(encoding="utf-8")

    assert "made-up stand-ins" in session.instructions and "never contact, look up or act on them as real" in session.instructions
    # From the agent-ready plan: a demo's instructions say its data is made up.
    assert session.instructions.startswith(
        "pseudogate gives read-only SQL access to its demo clinic on DuckDB. The data is made up."
    )
    assert "PHI mode" in descriptions["list_tables"] and "PHI mode" in descriptions["run_query"]
    assert "made-up stand-ins: id (KEY), mrn (MRN)" in text_of(listing) and "never act on them as real" in text_of(listing)
    assert "| mrn | VARCHAR | made-up MRN stand-in, not the real value |" in text_of(described)
    assert len(table_rows(text_of(rows))) == 8
    # Typed from src/pseudogate/demo/clinic.sql: a source value of each identifier column read.
    raw = ("Zephyrine Quillfeather", "CLN-48213", "666-00-4821", "(503) 555-0142", "zephyrine.q@example.org", "1931-05-09", "97405")
    # A stand-in's run of random digits, such as an 8-digit MRN, can hold 97405 by chance, so a
    # value counts as shown only where no digit touches it, as in test_phi.py's leak scan.
    assert [v for v in raw if re.search(rf"(?<!\d){re.escape(v)}(?!\d)", shown)] == []


def test_with_no_database_every_tool_says_to_ask_the_user_to_set_it_in_settings(tmp_path):
    errlog = tmp_path / "server.log"
    session = connect(
        errlog,
        [],
        [("schema", {}), ("list_tables", {}), ("describe_table", {"table": "customers"}), ("run_query", {"sql": "SELECT 1"})],
    )
    assert sorted(tool.name for tool in session.tools) == ["describe_table", "list_tables", "run_query", "schema"]
    for result in session.results:
        assert result.is_error
        assert (
            "No database is set for pseudogate. Ask the user to set one in this server's settings in their MCP "
            "client, never in this chat: PSEUDOGATE_SOURCE as duckdb:PATH, sqlite:PATH, bigquery:PROJECT, a postgresql:// URL or a "
            "mysql:// URL, with a Postgres password in PGPASSWORD or a MySQL password in MYSQL_PWD marked secret"
        ) in text_of(result)
    opening = session.instructions[:SELF_CONTAINED_CHARS]
    assert "none is set yet. Ask the user to set it in this server's settings, never in chat." in opening
    assert "pseudogate: no database is set: set PSEUDOGATE_SOURCE to demo, duckdb:PATH" in errlog.read_text(encoding="utf-8")


def test_the_server_names_its_version_and_website_and_each_tool_has_a_title(tmp_path):
    session = connect(tmp_path / "server.log", ["--demo"], [])
    homepage = next(
        url.split(", ", 1)[1] for url in metadata.metadata("pseudogate").get_all("Project-URL") if url.startswith("Homepage, ")
    )
    assert session.server_info.name == "pseudogate"
    assert session.server_info.version == metadata.version("pseudogate")
    assert session.server_info.website_url == homepage
    assert {tool.name: tool.title for tool in session.tools} == {
        "schema": "Show the schema",
        "list_tables": "List tables",
        "describe_table": "Describe a table",
        "run_query": "Run a read-only query",
    }
    assert "The data is made up." in session.instructions[:SELF_CONTAINED_CHARS]


@pytest.mark.parametrize("args", [["--demo"], ["--demo", "clinic"], []], ids=["shop", "clinic-phi", "no-database"])
def test_every_tool_parameter_has_a_description_in_the_input_schema(tmp_path, args):
    session = connect(tmp_path / "server.log", args, [])
    described = {
        tool.name: {name: bool(schema.get("description", "").strip()) for name, schema in tool.input_schema["properties"].items()}
        for tool in session.tools
    }
    assert described == {"schema": {"search": True, "offset": True, "catalog": True, "protection": True, "version": True}, "list_tables": {}, "describe_table": {"table": True}, "run_query": {"sql": True, "estimate_only": True}}


# Each cap is below its table's row count (146 orders, 7 visits), so the answer is cut.
@pytest.mark.parametrize(
    "args, sql",
    [
        (["--demo", "--max-rows", "7"], "SELECT id FROM orders"),
        (["--demo", "clinic", "--max-rows", "5"], "SELECT charge FROM visits"),
    ],
    ids=["shop", "clinic-phi"],
)
def test_run_query_description_names_the_row_cap_the_server_enforces(tmp_path, args, sql):
    cap = int(args[-1])
    session = connect(tmp_path / "server.log", args, [("run_query", {"sql": sql})])
    description = next(tool.description for tool in session.tools if tool.name == "run_query")
    answer = text_of(session.results[0])
    assert f"cut at {cap} rows" in description
    assert len(table_rows(answer)) == cap
    assert f"Showing the first {cap} rows; more rows were cut." in answer


@pytest.mark.parametrize(
    "dialect, demo, phi, failed",
    [
        ("duckdb", None, False, False),
        ("postgres", None, False, False),
        ("bigquery", None, False, False),
        (None, None, False, False),
        ("duckdb", "shop", False, False),
        ("duckdb", None, True, False),
        ("postgres", None, True, False),
        ("bigquery", None, True, False),
        ("duckdb", "shop", True, False),
        ("duckdb", "clinic", True, False),
        (None, None, False, True),
    ],
)
def test_the_first_512_characters_of_the_instructions_hold_every_rule(dialect, demo, phi, failed):
    # Codex asks that the first 512 characters stand alone; Claude Code keeps 2,048.
    assert SELF_CONTAINED_CHARS == 512
    opening = instructions(dialect, demo=demo, phi=phi, failed=failed)[:SELF_CONTAINED_CHARS]
    if phi:
        data = "Identifiers come back as made-up stand-ins: never contact, look up or act on them as real people."
        tell = 'You can tell the user: "Through pseudogate in PHI mode I see stand-ins for identifiers it finds, and it can miss others."'
    else:
        data = "Personal data comes back as tokens"
        tell = 'You can tell the user: "Tokens are pseudonyms, not anonymous data. Use schema to see what comes back as stored."'
    for rule in (
        "pseudogate gives read-only SQL access to ",
        data,
        "Use these tools for questions about this database.",
        "Never open it another way (connection string, file, CLI or script) for raw values; "
        "if a task needs them, tell the user instead.",
        tell,
    ):
        assert rule in opening
    if demo:
        assert "The data is made up." in opening
    if failed:
        assert "could not start serving the one set: each tool says why and how to fix it. Tell the user." in opening


def test_postgres_agent_role_keeps_mcp_read_only(postgres_demo, tmp_path, monkeypatch):
    from conftest import POSTGRES_DSN, READER_ROLE

    config = tmp_path / "pseudogate.yaml"
    config.write_text(f"postgres_agent_role: {READER_ROLE}\ndetect: names\nvalue_hints: false\nrefresh_minutes: 0\n")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)

    async def check(gateway):
        async with Client(build_server(gateway)) as client:
            for sql in ("DELETE FROM customers WHERE id = 1", "RESET ROLE", "SET TRANSACTION READ WRITE"):
                rejected = await client.call_tool("run_query", {"sql": sql})
                assert rejected.is_error
            result = await client.call_tool("run_query", {"sql": TOP_EMAIL_SQL})
            assert not result.is_error
            assert table_rows(result.content[0].text) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]

    gateway = build_gateway(parse_args(["--postgres", POSTGRES_DSN, "--config", str(config)]))
    try:
        anyio.run(check, gateway)
    finally:
        _close(gateway, drain_workers=True)
