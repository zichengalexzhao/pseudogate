"""--connection NAME: the server, check, reveal, token, suggest, serve-pg and serve-http read a
connection's token key and database password from the system's secret store.

Intent, from the server-reads-store part of the approved setup page plan: a person keeps the token
key and the database password out of every client file with `pseudogate secret set --connection
NAME ITEM`, and pseudogate reads them from there. A variable the person already set wins
(PSEUDOGATE_TOKEN_KEY, a password in the address, PGPASSWORD, MYSQL_PWD), so a setup that worked
before works the same. The store's password goes to the driver as an argument, never into
os.environ. When the store cannot be read, holds no password, or the database refuses it, the server
over stdio keeps running and every tool says why and names `pseudogate secret set --connection NAME
database-password` as the person's own step, never asking for a password in chat; at a tool call at
least RETRY_SECONDS after the last try it reads the store again, so the tools start working once the
person saves the password, with no restart. check says which items are saved, and warns, naming the
file and the variable, when a client's user-level file holds one of those secrets in plain text for
a pseudogate server. No log line, tool reply or check output holds a secret.

Every test uses a stand-in store (tests/memory_keyring.py), counted as a system store, and never a
real one: in this process an in-memory one, and in a started server one held in the parent process
that the test can change while the server runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import anyio
import keyring.core
import pytest
from conftest import (
    MYSQL_PASSWORD,
    MYSQL_READER,
    POSTGRES_DSN,
    READER_PASSWORD,
    READER_ROLE,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
)
from memory_keyring import MemoryKeyring, close_all, endpoint, hold
from mcp import Client, StdioServerParameters, stdio_client
from terminal import environment, run

from pseudogate import credentials, keystore
from pseudogate.cli import (
    apply_source,
    build_endpoint,
    build_gateway,
    parse_args,
    parse_serve_http_args,
    parse_serve_pg_args,
    parse_suggest_args,
    run_check,
    run_suggest,
)
from pseudogate.demo import DEMO_CONFIG, build_demo_duckdb

TESTS = Path(__file__).parent
MADE_UP_KEY = "made-up-connection-key-4f9c2a7e1b"
MADE_UP_PASSWORD = "made-up-db-password-Qz81"
TOP_EMAIL_SQL = f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}"
CALLS = [("schema", {}), ("list_tables", {}), ("describe_table", {"table": "customers"}), ("run_query", {"sql": TOP_EMAIL_SQL})]
# A started server: the stand-in store at the loopback port argv[1] names, counted as a system store,
# or no system store when argv[1] is empty; the retry wait argv[2] sets; then the real command line.
CHILD = """
import sys, keyring, memory_keyring
from keyring.backends import fail
from pseudogate import keystore, server
keystore.SYSTEM_STORES["memory_keyring.RemoteKeyring"] = "the test store"
keyring.set_keyring(memory_keyring.RemoteKeyring(sys.argv[1]) if sys.argv[1] else fail.Keyring())
server.RETRY_SECONDS = float(sys.argv[2])
from pseudogate.cli import main
main(sys.argv[3:])
"""
SAVE_PASSWORD = "pseudogate secret set --connection shop database-password"


@pytest.fixture(autouse=True)
def close_subprocess_stores():
    yield
    close_all()


@pytest.fixture
def store(monkeypatch) -> MemoryKeyring:
    """An in-memory store for this process, counted as a system store for the test."""
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
    return backend


def saved(backend: MemoryKeyring, **items: str) -> MemoryKeyring:
    """``backend`` holding each item (token_key, database_password) for connection shop."""
    for item, value in items.items():
        backend.entries["pseudogate", f"shop/{item.replace('_', '-')}"] = value
    return backend


def child_env(**changes) -> dict:
    """The test run's environment with no PSEUDOGATE_ variable or password variable, the tests folder
    on PYTHONPATH for the stand-in store, and each change."""
    env = environment(**{"PSEUDOGATE_TOKEN_KEY": None, "PGPASSWORD": None, "MYSQL_PWD": None, **changes})
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS), env.get("PYTHONPATH")]))
    return env


def serve(store_id: Path | None, args: list[str], steps, *, env: dict, retry_seconds: float = 5, log: Path):
    """Start the server with the stand-in store identified by ``store_id``, or no system store for None, as an
    MCP client does; return the instructions and what ``steps(call)`` returns, where
    ``call(name, arguments)`` gives (is_error, text)."""
    store = "" if store_id is None else endpoint(store_id)
    params = StdioServerParameters(command=sys.executable, args=["-c", CHILD, store, str(retry_seconds), *args], env=env)

    async def session():
        with log.open("a", encoding="utf-8") as errlog, anyio.fail_after(120):
            async with Client(stdio_client(params, errlog=errlog)) as client:

                async def call(name, arguments):
                    result = await client.call_tool(name, arguments)
                    return result.is_error, "\n".join(part.text for part in result.content)

                return client.instructions or "", await steps(call)

    return anyio.run(session)


def answers_to_every_call(store_id: Path, args: list[str], *, env: dict, log: Path):
    async def steps(call):
        return [await call(name, arguments) for name, arguments in CALLS]

    return serve(store_id, args, steps, env=env, log=log)


def only_cell(reply: str) -> str:
    """The one value of a one-row, one-column run_query reply: a header, a rule, the row, a count."""
    header, rule, row, count = reply.splitlines()
    return row.strip("| ")


def top_email(answers) -> str:
    is_error, text = answers[-1]
    assert not is_error, text
    return only_cell(text)


def tool_error(reply: tuple[bool, str]) -> str:
    """A tool's error text, without the line the MCP SDK puts before it."""
    is_error, text = reply
    assert is_error, text
    head, separator, rest = text.partition(": ")
    assert head.startswith("Error executing tool "), text
    return rest


@pytest.mark.parametrize("database", ["demo", "duckdb"])
def test_a_key_saved_for_the_connection_gives_the_tokens_the_same_key_in_the_environment_gives(tmp_path, database):
    if database == "demo":
        source = ["--demo"]
    else:
        source = ["--duckdb", str(build_demo_duckdb(tmp_path / "shop.duckdb")), "--config", str(DEMO_CONFIG)]
    detected = ["--detected-file", str(tmp_path / "detected.yaml")]
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY})
    log = tmp_path / "server.log"
    from_store, answers = answers_to_every_call(
        store_id, [*source, *detected, "--connection", "shop"], env=child_env(), log=log
    )
    from_env, env_answers = answers_to_every_call(
        tmp_path / "empty-store.json", [*source, *detected], env=child_env(PSEUDOGATE_TOKEN_KEY=MADE_UP_KEY), log=log
    )
    assert top_email(answers) == top_email(env_answers) == expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
    assert "tokens stay the same only until this server restarts" not in from_store
    everything = from_store + "".join(text for _, text in answers) + log.read_text(encoding="utf-8")
    assert MADE_UP_KEY not in everything


def test_pseudogate_connection_names_the_connection_as_the_option_does(tmp_path, store, monkeypatch):
    saved(store, token_key=MADE_UP_KEY)
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY", raising=False)
    environ = {"PSEUDOGATE_CONNECTION": "shop"}
    args = parse_args(["--demo", "--detected-file", str(tmp_path / "detected.yaml")])
    apply_source(args, environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()


@pytest.mark.parametrize("given", ["--connection", "PSEUDOGATE_CONNECTION"])
def test_a_connection_name_that_is_not_one_is_refused_without_repeating_it(given):
    typed = "shop pass=made-up"
    args = parse_args(["--demo", "--connection", typed] if given == "--connection" else ["--demo"])
    with pytest.raises(ValueError) as refused:
        apply_source(args, {"PSEUDOGATE_CONNECTION": typed} if given != "--connection" else {})
    assert str(refused.value) == f"{given}: a connection name must be letters, digits, hyphens or underscores"


def test_the_environment_key_wins_over_the_saved_one(tmp_path, store, monkeypatch):
    saved(store, token_key=MADE_UP_KEY)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = parse_args(["--demo", "--connection", "shop", "--detected-file", str(tmp_path / "detected.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"], TEST_KEY) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()


def test_with_no_key_saved_the_agent_is_told_how_the_user_saves_one(tmp_path):
    store_id = tmp_path / "store.json"
    hold(store_id, {})
    instructions, answers = answers_to_every_call(
        store_id, ["--demo", "--connection", "shop"], env=child_env(), log=tmp_path / "server.log"
    )
    note = (
        "PSEUDOGATE_TOKEN_KEY is not set and connection shop has no saved token key, so tokens stay the same only "
        "until this server restarts: a token from an earlier session will not match the same value. If the user "
        "needs tokens that stay the same across restarts, they can save a key by running pseudogate secret set "
        "--connection shop token-key in their own terminal, never in this chat."
    )
    assert note in instructions
    assert note in answers[1][1]  # list_tables


def test_a_store_that_cannot_be_read_keeps_the_server_running_and_a_call_after_the_wait_serves(tmp_path):
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY}, locked=True)
    log = tmp_path / "server.log"
    wait = 3

    async def steps(call):
        first = await call("run_query", {"sql": TOP_EMAIL_SQL})
        hold(store_id, {"shop/token-key": MADE_UP_KEY})
        # Within the wait of the last try, the store is not read again.
        inside_the_wait = await call("run_query", {"sql": TOP_EMAIL_SQL})
        await anyio.sleep(wait + 0.5)
        after_the_wait = await call("run_query", {"sql": TOP_EMAIL_SQL})
        return first, inside_the_wait, after_the_wait

    instructions, (first, inside_the_wait, after_the_wait) = serve(
        store_id, ["--demo", "--connection", "shop"], steps, env=child_env(), retry_seconds=wait, log=log
    )
    expected = (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause is fixed. "
        "It tries again at a tool call, at most once every 3 seconds, so no restart is needed: could not read the "
        "secrets of connection shop: the test store could not read token-key for connection shop: the store is locked"
    )
    assert tool_error(first) == tool_error(inside_the_wait) == expected
    assert after_the_wait[0] is False
    assert only_cell(after_the_wait[1]) == expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
    assert MADE_UP_KEY not in instructions + "".join(text for _, text in (first, after_the_wait)) + log.read_text()


def test_locked_store_retries_reuse_the_demo_database(tmp_path):
    """Approved live recovery must not leave another demo database behind on each locked read."""
    store_id = tmp_path / "store.json"
    hold(store_id, {}, locked=True)
    scratch = tmp_path / "server-tmp"
    scratch.mkdir()

    async def steps(call):
        replies = [await call(name, arguments) for name, arguments in CALLS]
        assert all("the store is locked" in tool_error(reply) for reply in replies)
        assert len(list(scratch.glob("pseudogate-demo-*/*.duckdb"))) <= 1
        hold(store_id, {"shop/token-key": MADE_UP_KEY})
        answer = await call("run_query", {"sql": TOP_EMAIL_SQL})
        assert top_email([answer]) == expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
        assert len(list(scratch.glob("pseudogate-demo-*/*.duckdb"))) == 1

    serve(
        store_id, ["--demo", "--connection", "shop"], steps,
        env=child_env(TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch)), retry_seconds=0,
        log=tmp_path / "server.log",
    )


def test_with_no_system_store_every_tool_says_so_and_waits_for_a_restart(tmp_path):
    """Nothing saved can fix a missing store: the person keeps the variables in the server's settings,
    which the server reads only at its start."""

    async def steps(call):
        return await call("run_query", {"sql": TOP_EMAIL_SQL})

    _, reply = serve(
        None, ["--demo", "--connection", "shop"], steps, env=child_env(), retry_seconds=0, log=tmp_path / "server.log"
    )
    assert tool_error(reply) == (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause is fixed "
        f"and this server restarts: could not read the secrets of connection shop: {keystore.NO_STORE}"
    )


def test_reveal_reads_the_key_saved_for_the_connection(tmp_path):
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY})
    token = expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
    code, output, _ = run(
        ["reveal", token, "--demo", "--connection", "shop"],
        tmp_path,
        env=child_env(),
        launcher=["-c", CHILD, endpoint(store_id), "5"],
    )
    assert (code, output) == (0, f"{token} = {TOP_CUSTOMER['email']} (main.customers.email)\n")


def test_reveal_with_no_key_saved_says_the_connection_has_none(tmp_path):
    store_id = tmp_path / "store.json"
    hold(store_id, {})
    token = expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
    code, output, _ = run(
        ["reveal", token, "--demo", "--connection", "shop"], tmp_path, env=child_env(), launcher=["-c", CHILD, endpoint(store_id), "5"]
    )
    assert (code, output) == (
        2,
        "pseudogate: PSEUDOGATE_TOKEN_KEY is not set and connection shop has no token-key saved: a server with these "
        "settings draws a new key at each start, and its tokens cannot be looked up\n",
    )


def test_token_reads_the_key_saved_for_the_connection(tmp_path):
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY})
    code, output, _ = run(
        ["token", "EMAIL", TOP_CUSTOMER["email"], "--demo", "--connection", "shop"],
        tmp_path,
        env=child_env(),
        launcher=["-c", CHILD, endpoint(store_id), "5"],
    )
    assert code == 0, output
    assert expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY) in output
    assert MADE_UP_KEY not in output


def test_serve_pg_serves_tokens_under_the_key_saved_for_the_connection(tmp_path, store, monkeypatch):
    saved(store, token_key=MADE_UP_KEY)
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY", raising=False)
    monkeypatch.setenv("PSEUDOGATE_PG_PASSWORD", "made-up-endpoint-password")
    args = parse_serve_pg_args(["--demo", "--connection", "shop", "--port", "0", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    server = build_endpoint(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY) in server.gateway.run_query(TOP_EMAIL_SQL)
    finally:
        server.close()
        server.gateway.backend.close()


def test_serve_http_serves_tokens_under_the_key_saved_for_the_connection(tmp_path, store, monkeypatch):
    saved(store, token_key=MADE_UP_KEY)
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY", raising=False)
    args = parse_serve_http_args([
        "--demo", "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml"),
        "--issuer", "https://idp.example.test", "--public-url", "https://p.example.test/mcp",
    ])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()


# check


def check_lines(args: list[str], environ: dict, folder: Path, home: Path):
    parsed = parse_args(args, check=True)
    report = run_check(parsed, environ, folder, home)
    return report, [(line.status, line.item, line.text) for line in report.lines]


def test_check_says_which_items_are_saved_and_never_their_values(tmp_path, store):
    saved(store, token_key=MADE_UP_KEY, database_password=MADE_UP_PASSWORD)
    home = tmp_path / "home"
    home.mkdir()
    report, lines = check_lines(["--demo", "--connection", "shop"], {}, tmp_path, home)
    assert ("ok", "key", "the token key is the one saved for connection shop") in lines
    assert ("ok", "secrets", "token-key for connection shop is saved in the test store") in lines
    assert (
        "ok", "secrets",
        "database-password for connection shop is saved in the test store, but this database takes no password, "
        "so it is not read",
    ) in lines
    for secret in (MADE_UP_KEY, MADE_UP_PASSWORD):
        assert secret not in report.text() + report.json()


def test_check_says_the_environment_key_wins_over_the_saved_one(tmp_path, store):
    saved(store, token_key=MADE_UP_KEY)
    home = tmp_path / "home"
    home.mkdir()
    report, lines = check_lines(["--demo", "--connection", "shop"], {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, tmp_path, home)
    assert ("ok", "key", "PSEUDOGATE_TOKEN_KEY is set") in lines
    assert (
        "ok", "secrets",
        "token-key for connection shop is saved in the test store, but PSEUDOGATE_TOKEN_KEY is set and wins, so it is not read",
    ) in lines
    assert MADE_UP_KEY not in report.text() + report.json() and TEST_KEY not in report.text() + report.json()


def test_check_with_no_key_saved_names_the_command_that_saves_one(tmp_path, store):
    home = tmp_path / "home"
    home.mkdir()
    _, lines = check_lines(["--demo", "--connection", "shop"], {}, tmp_path, home)
    assert (
        "warn", "key",
        "PSEUDOGATE_TOKEN_KEY is not set and connection shop has no token-key saved, so tokens change each time the "
        "server restarts; save a key with pseudogate secret set --connection shop token-key in your own terminal",
    ) in lines
    assert not [line for line in lines if line[1] == "secrets"]


@pytest.mark.parametrize("env_key,status,ready", [(None, "problem", False), (TEST_KEY, "warn", True)])
def test_check_is_ready_only_when_startup_does_not_need_the_unavailable_store(tmp_path, monkeypatch, env_key, status, ready):
    """Check is a startup check: an env key already suffices for the demo, regardless of inventory."""
    from keyring.backends import fail

    monkeypatch.setattr(keyring.core, "_keyring_backend", fail.Keyring())
    home = tmp_path / "home"
    home.mkdir()
    environ = {"PSEUDOGATE_TOKEN_KEY": env_key} if env_key is not None else {}
    report, lines = check_lines(["--demo", "--connection", "shop"], environ, tmp_path, home)
    assert [line for line in lines if line[1] == "secrets"] == [
        (status, "secrets", f"could not read the secrets of connection shop: {keystore.NO_STORE}")
    ]
    assert report.ready is ready


def write_client_files(home: Path) -> None:
    """Each client's user-level file, as a person who pasted secrets into it by hand would leave it."""
    uvx = "/opt/made-up/bin/uvx"
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {
            "pseudogate-postgres": {
                "type": "stdio", "command": uvx,
                "args": ["--from", "pseudogate[postgres]", "pseudogate", "--postgres", "postgresql://reader@db.example/shop"],
                "env": {"PSEUDOGATE_TOKEN_KEY": MADE_UP_KEY, "PGPASSWORD": MADE_UP_PASSWORD},
            },
            "pseudogate-referenced": {"command": uvx, "args": ["pseudogate"], "env": {"PGPASSWORD": "${PGPASSWORD}"}},
            "other-server": {"command": "made-up-tool", "args": [], "env": {"PGPASSWORD": MADE_UP_PASSWORD}},
            "pseudogate-tools": {"command": "pseudogate-tools", "args": [], "env": {"PGPASSWORD": MADE_UP_PASSWORD}},
        },
        "projects": {
            "/made-up/project": {"mcpServers": {"shop-db": {
                "command": "pseudogate", "args": ["--connection", "shop", "--postgres", "postgresql://reader@db.example/shop"],
                "env": {"PGPASSWORD": MADE_UP_PASSWORD},
            }}},
        },
    }))
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        "[mcp_servers.pseudogate-mysql]\n"
        f'command = "{uvx}"\n'
        'args = ["--from", "pseudogate[mysql]", "pseudogate", "--mysql", "mysql://reader@db.example/shop"]\n\n'
        "[mcp_servers.pseudogate-mysql.env]\n"
        f'MYSQL_PWD = "{MADE_UP_PASSWORD}"\n'
    )
    (home / ".gemini").mkdir()
    (home / ".gemini" / "settings.json").write_text(json.dumps({
        "mcpServers": {"pseudogate": {"command": uvx, "args": ["pseudogate", "--demo"], "env": {"PSEUDOGATE_TOKEN_KEY": MADE_UP_KEY}}}
    }))


def warning(where, server, variable):
    return (
        "warn", "secrets",
        f"{where} holds {variable} in plain text for the pseudogate server {server}, where any program that reads "
        "the file can read it. See Secret store in the pseudogate README before changing this entry. "
        "This check does not move it",
    )


def test_check_warns_for_each_secret_a_clients_user_file_holds_in_plain_text_and_never_shows_it(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    write_client_files(home)
    folder = tmp_path / "project"
    folder.mkdir()
    report, lines = check_lines(["--demo"], {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, folder, home)
    assert [line for line in lines if line[1] == "secrets"] == [
        warning("~/.claude.json", "pseudogate-postgres", "PSEUDOGATE_TOKEN_KEY"),
        warning("~/.claude.json", "pseudogate-postgres", "PGPASSWORD"),
        warning("~/.claude.json", "shop-db", "PGPASSWORD"),
        warning("~/.codex/config.toml", "pseudogate-mysql", "MYSQL_PWD"),
        warning("~/.gemini/settings.json", "pseudogate", "PSEUDOGATE_TOKEN_KEY"),
    ]
    for secret in (MADE_UP_KEY, MADE_UP_PASSWORD):
        assert secret not in report.text() + report.json()


def test_check_in_the_home_folder_keeps_one_warning_per_entry_and_warns_about_a_dotenv_key(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    write_client_files(home)
    gemini_file = home / ".gemini/settings.json"
    gemini = json.loads(gemini_file.read_text())
    gemini["mcpServers"]["clinic"] = {
        "command": "uvx", "args": ["pseudogate", "--demo", "clinic"], "env": {"PSEUDOGATE_TOKEN_KEY": TEST_KEY},
    }
    gemini_file.write_text(json.dumps(gemini))
    (home / ".env").write_text(f"PSEUDOGATE_TOKEN_KEY={MADE_UP_KEY}\n")
    _, lines = check_lines(["--demo"], {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, home, home)
    assert [line for line in lines if ".gemini/settings.json" in line[2]] == [
        warning("~/.gemini/settings.json", "pseudogate", "PSEUDOGATE_TOKEN_KEY"),
        warning("~/.gemini/settings.json", "clinic", "PSEUDOGATE_TOKEN_KEY"),
    ]
    assert [(status, item) for status, item, text in lines if text.startswith("the file .env:")] == [("warn", "key")]


def test_check_reads_a_claude_code_file_past_the_size_of_a_credentials_file(tmp_path):
    """Claude Code keeps its history in ~/.claude.json, which grows past the size check reads of a
    credentials file; the server entries in it are still there to warn about."""
    home = tmp_path / "home"
    home.mkdir()
    history = [{"display": "made-up prompt " * 60} for _ in range(credentials.MAX_FILE_BYTES // 800)]
    (home / ".claude.json").write_text(json.dumps({
        "projects": {"/made-up/project": {"history": history}},
        "mcpServers": {"pseudogate": {"command": "uvx", "args": ["pseudogate", "--demo"], "env": {"PSEUDOGATE_TOKEN_KEY": MADE_UP_KEY}}},
    }))
    assert (home / ".claude.json").stat().st_size > credentials.MAX_FILE_BYTES
    folder = tmp_path / "project"
    folder.mkdir()
    _, lines = check_lines(["--demo"], {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, folder, home)
    assert [line for line in lines if line[1] == "secrets"] == [
        warning("~/.claude.json", "pseudogate", "PSEUDOGATE_TOKEN_KEY")
    ]


# Postgres: run when PSEUDOGATE_TEST_POSTGRES_DSN names a scratch server (conftest.py).


def reader_address() -> str:
    """The demo database as the reader role, with no password in the address."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(POSTGRES_DSN)
    params.pop("password", None)
    params["user"] = READER_ROLE
    return make_conninfo(**params)


def test_a_missing_password_names_the_save_step_and_a_call_after_it_is_saved_serves(tmp_path, postgres_demo):
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY})
    address = reader_address()
    wait = 2

    async def steps(call):
        missing = [await call(name, arguments) for name, arguments in CALLS]
        hold(store_id, {"shop/token-key": MADE_UP_KEY, "shop/database-password": "made-up-wrong-password-55"})
        await anyio.sleep(wait + 0.5)
        wrong = await call("run_query", {"sql": TOP_EMAIL_SQL})
        hold(store_id, {"shop/token-key": MADE_UP_KEY, "shop/database-password": READER_PASSWORD})
        await anyio.sleep(wait + 0.5)
        right = await call("run_query", {"sql": TOP_EMAIL_SQL})
        return missing, wrong, right

    log = tmp_path / "server.log"
    instructions, (missing, wrong, right) = serve(
        store_id, ["--postgres", address, "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")],
        steps, env=child_env(), retry_seconds=wait, log=log,
    )
    from pseudogate.source import postgres_target

    server = postgres_target(address, {}).server
    retrying = (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause is fixed. "
        f"It tries again at a tool call, at most once every {wait} seconds, so no restart is needed: "
    )
    for reply in missing:
        assert tool_error(reply) == (
            f"{retrying}Postgres at {server} asks role {READER_ROLE} for a password and none is set; save it in the "
            f"system's secret store by running {SAVE_PASSWORD} in your own terminal, never in chat"
        )
    assert tool_error(wrong) == (
        f"{retrying}Postgres at {server} refused the password for role {READER_ROLE}; save the right password in the "
        f"system's secret store by running {SAVE_PASSWORD} in your own terminal, never in chat"
    )
    assert right[0] is False and only_cell(right[1]) == expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)
    everything = instructions + "".join(text for _, text in [*missing, wrong, right]) + log.read_text(encoding="utf-8")
    for secret in (MADE_UP_KEY, READER_PASSWORD, "made-up-wrong-password-55"):
        assert secret not in everything


def test_a_refused_saved_password_is_not_sent_again_until_the_saved_one_changes(tmp_path, postgres_demo):
    """The review's question, answered "sign in again only when the saved password has changed": an
    agent calling tools must not send the database a failed sign-in every few seconds, where the
    database or its directory may lock the role after several. Seen here by making the refused
    password the right one at the database alone: the server does not try it again even after a
    temporary store error."""
    import psycopg
    from psycopg import sql

    wrong = "made-up-wrong-password-55"
    store_id = tmp_path / "store.json"
    refused_values = {"shop/token-key": MADE_UP_KEY, "shop/database-password": wrong}
    hold(store_id, refused_values)

    def set_reader_password(password: str) -> None:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(READER_ROLE), password))

    async def steps(call):
        refused = await call("run_query", {"sql": TOP_EMAIL_SQL})
        hold(store_id, refused_values, locked=True)
        locked = await call("run_query", {"sql": TOP_EMAIL_SQL})
        set_reader_password(wrong)
        hold(store_id, refused_values)
        unchanged = await call("run_query", {"sql": TOP_EMAIL_SQL})
        set_reader_password(READER_PASSWORD)
        hold(store_id, {"shop/token-key": MADE_UP_KEY, "shop/database-password": READER_PASSWORD})
        changed = await call("run_query", {"sql": TOP_EMAIL_SQL})
        return refused, locked, unchanged, changed

    try:
        _, (refused, locked, unchanged, changed) = serve(
            store_id,
            ["--postgres", reader_address(), "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")],
            steps, env=child_env(), retry_seconds=0, log=tmp_path / "server.log",
        )
    finally:
        set_reader_password(READER_PASSWORD)
    assert "refused the password for role" in tool_error(refused)
    assert "the store is locked" in tool_error(locked)
    assert tool_error(unchanged) == tool_error(refused)
    assert changed[0] is False and only_cell(changed[1]) == expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY)


def test_a_refused_pgpassword_with_a_connection_named_waits_for_a_restart(tmp_path, postgres_demo):
    """PGPASSWORD wins, so the store is never read for it: the person fixes it in the server's settings,
    which the server reads only at its start."""
    store_id = tmp_path / "store.json"
    hold(store_id, {"shop/token-key": MADE_UP_KEY, "shop/database-password": READER_PASSWORD})
    address = reader_address()

    async def steps(call):
        return await call("run_query", {"sql": TOP_EMAIL_SQL})

    _, reply = serve(
        store_id, ["--postgres", address, "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")],
        steps, env=child_env(PGPASSWORD="made-up-wrong-password-55"), retry_seconds=0, log=tmp_path / "server.log",
    )
    from pseudogate.source import SECRET_SETTINGS, postgres_target

    assert tool_error(reply) == (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause is fixed "
        f"and this server restarts: Postgres at {postgres_target(address, {}).server} refused the password for role "
        f"{READER_ROLE}; set the right password in PGPASSWORD {SECRET_SETTINGS}"
    )


def test_a_password_in_the_address_wins_over_the_saved_one(tmp_path, store, postgres_demo, monkeypatch):
    from psycopg.conninfo import make_conninfo

    saved(store, token_key=MADE_UP_KEY, database_password="made-up-wrong-password-55")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY", raising=False)
    address = make_conninfo(reader_address(), password=READER_PASSWORD)
    args = parse_args(["--postgres", address, "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"], MADE_UP_KEY) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()
    home = tmp_path / "home"
    home.mkdir()
    report, lines = check_lines(["--postgres", address, "--connection", "shop"], {}, tmp_path, home)
    assert (
        "ok", "secrets",
        "database-password for connection shop is saved in the test store, but the address in --postgres holds a "
        "password, which wins, so it is not read",
    ) in lines
    assert report.ready, lines
    for secret in (MADE_UP_KEY, READER_PASSWORD, "made-up-wrong-password-55"):
        assert secret not in report.text() + report.json()


def test_a_postgres_application_name_does_not_count_as_an_address_password(tmp_path, store, postgres_demo, monkeypatch):
    """The approved precedence uses the password option, not words inside another libpq option."""
    saved(store, token_key=MADE_UP_KEY, database_password=READER_PASSWORD)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    address = reader_address() + r" application_name=shop\ dashboard\ password=unused"
    home = tmp_path / "home"
    home.mkdir()
    report, lines = check_lines(["--postgres", address, "--connection", "shop"], {}, tmp_path, home)
    assert report.ready, lines
    assert ("ok", "secrets", "database-password for connection shop is saved in the test store") in lines


def test_pgpassword_wins_over_the_saved_password(tmp_path, store, postgres_demo, monkeypatch):
    saved(store, database_password="made-up-wrong-password-55")
    monkeypatch.setenv("PGPASSWORD", READER_PASSWORD)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = parse_args(["--postgres", reader_address(), "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"]) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()


def test_the_saved_password_reaches_the_driver_and_not_the_environment(tmp_path, store, postgres_demo, monkeypatch):
    saved(store, database_password=READER_PASSWORD)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = parse_args(["--postgres", reader_address(), "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"]) in gateway.run_query(TOP_EMAIL_SQL)
        assert READER_PASSWORD not in os.environ.values()
        child = subprocess.run(
            [sys.executable, "-c", "import os, sys; sys.stdout.write('\\n'.join(os.environ.values()))"],
            capture_output=True, text=True, check=True,
        )
        assert READER_PASSWORD not in child.stdout
    finally:
        gateway.backend.close()


def test_suggest_signs_in_with_the_saved_password(store, postgres_demo, monkeypatch):
    saved(store, database_password=READER_PASSWORD)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    args = parse_suggest_args(["--postgres", reader_address(), "--connection", "shop"])
    apply_source(args, os.environ)
    text = run_suggest(args)
    assert "customers" in text
    assert READER_PASSWORD not in text


def test_check_with_a_wrong_saved_password_names_the_save_step_and_never_the_password(tmp_path, store, postgres_demo):
    saved(store, token_key=MADE_UP_KEY, database_password="made-up-wrong-password-55")
    home = tmp_path / "home"
    home.mkdir()
    address = reader_address()
    report, lines = check_lines(["--postgres", address, "--connection", "shop"], {}, tmp_path, home)
    from pseudogate.source import postgres_target

    assert (
        "problem", "database",
        f"Postgres at {postgres_target(address, {}).server} refused the password for role {READER_ROLE}; save the right "
        f"password in the system's secret store by running {SAVE_PASSWORD} in your own terminal, never in chat",
    ) in lines
    assert ("ok", "secrets", "database-password for connection shop is saved in the test store") in lines
    for secret in (MADE_UP_KEY, "made-up-wrong-password-55"):
        assert secret not in report.text() + report.json()


# MySQL and MariaDB: run when PSEUDOGATE_TEST_MYSQL_URL or PSEUDOGATE_TEST_MARIADB_URL names a scratch server.


def test_the_saved_password_signs_in_to_mysql_and_mariadb_and_stays_out_of_the_environment(
    tmp_path, store, mysql_server, monkeypatch
):
    saved(store, database_password=MYSQL_PASSWORD)
    monkeypatch.delenv("MYSQL_PWD", raising=False)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    address = mysql_server.url(MYSQL_READER).replace(f":{MYSQL_PASSWORD}@", "@")
    args = parse_args(["--mysql", address, "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"]) in gateway.run_query(TOP_EMAIL_SQL)
        assert MYSQL_PASSWORD not in os.environ.values()
    finally:
        gateway.backend.close()


def test_mysql_pwd_wins_over_the_saved_password(tmp_path, store, mysql_server, monkeypatch):
    saved(store, database_password="made-up-wrong-password-55")
    monkeypatch.setenv("MYSQL_PWD", MYSQL_PASSWORD)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    address = mysql_server.url(MYSQL_READER).replace(f":{MYSQL_PASSWORD}@", "@")
    args = parse_args(["--mysql", address, "--connection", "shop", "--detected-file", str(tmp_path / "d.yaml")])
    apply_source(args, os.environ)
    gateway = build_gateway(args)
    try:
        assert expected_token("EMAIL", TOP_CUSTOMER["email"]) in gateway.run_query(TOP_EMAIL_SQL)
    finally:
        gateway.backend.close()


def test_subprocess_store_holds_values_without_a_credential_file(tmp_path):
    """The secret-read setup must not persist the subprocess fixture's credentials."""
    from memory_keyring import RemoteKeyring

    path = tmp_path / "store.json"
    try:
        hold(path, {"shop/database-password": "made-up-db-password-x53"})
        store = RemoteKeyring(endpoint(path))
        assert store.get_password("pseudogate", "shop/database-password") == "made-up-db-password-x53"
        hold(path, {"shop/database-password": "made-up-db-password-x53"}, locked=True)
        import socket
        from keyring.errors import KeyringLocked

        with socket.create_connection(("127.0.0.1", int(endpoint(path))), timeout=5) as connection:
            with connection.makefile("rwb") as stream:
                stream.write(b'["pseudogate", "shop/database-password"]\n')
                stream.flush()
                assert json.loads(stream.readline()) == {"locked": True, "value": None}
        with pytest.raises(KeyringLocked):
            store.get_password("pseudogate", "shop/database-password")
        assert list(tmp_path.iterdir()) == []
    finally:
        close_all()
