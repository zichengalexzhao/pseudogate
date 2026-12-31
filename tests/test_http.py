"""`pseudogate serve-http`: MCP over Streamable HTTP with sign-in through the team's identity provider.

Intent: the project's plan asks for an HTTP mode that claude.ai custom connectors and
ChatGPT developer mode can reach on a copy a team hosts itself: Streamable HTTP at /mcp,
OAuth sign-in with dynamic client registration or a Client ID Metadata Document against
the team's own identity provider, no fixed API keys, each tool annotated with title,
readOnlyHint and openWorldHint, the audit log recording the signed-in caller, and a
default bind of 127.0.0.1. Its checks: an MCP client signs in through a scratch identity
provider and gets tokens on the demo; a request without sign-in is refused; the bypass
set passes over HTTP.

Each test talks to a real `python -m pseudogate serve-http` process over loopback HTTP,
with tests/scratch_idp.py as the identity provider.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import anyio
import httpx2
import jwt
import pytest
import scratch_idp
import yaml
from conftest import POSTGRES_DSN, READER_PASSWORD, READER_ROLE, TEST_KEY, TOP_CUSTOMER, expected_token, table_rows
from cryptography.hazmat.primitives import serialization
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata
from mcp.types import Implementation
from test_bypass import CASES

from pseudogate import oauth
from pseudogate.cli import main, parse_serve_http_args
from pseudogate.demo import DEMO_CONFIG

SCOPE = "pseudogate.read"
REDIRECT_URI = "http://localhost:3118/callback"  # never listened on: the test reads the redirect itself
METADATA_URL = "https://client.example.test/pseudogate-tests/client.json"
TOP_EMAIL_SQL = f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}"


@dataclass
class Served:
    url: str
    audit: Path
    process: subprocess.Popen

    @property
    def origin(self) -> str:
        return self.url.removesuffix("/mcp")

    def audit_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def idp():
    documents = {
        METADATA_URL: {
            "client_id": METADATA_URL,
            "client_name": "pseudogate tests",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
    }
    provider, running = scratch_idp.start(documents)
    yield provider
    running.stop()


def serve(idp, folder: Path, source: list[str], env: dict[str, str] | None = None) -> Served:
    """Start `pseudogate serve-http` with no --host, and wait until it answers."""
    sock = scratch_idp.loopback_socket()
    port = sock.getsockname()[1]
    sock.close()
    url = f"http://127.0.0.1:{port}/mcp"
    # Names only: value checks would load Presidio and hold queries until they finish.
    settings = yaml.safe_load(DEMO_CONFIG.read_text(encoding="utf-8"))
    settings.update(detect="names", dbt_manifest=str(DEMO_CONFIG.parent / settings["dbt_manifest"]))
    config = folder / "pseudogate.yaml"
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    audit = folder / "audit.jsonl"
    command = [
        sys.executable, "-m", "pseudogate", "serve-http", *source,
        "--config", str(config), "--detected-file", str(folder / "detected.yaml"), "--audit-log", str(audit),
        "--issuer", idp.issuer, "--public-url", url, "--port", str(port), "--scope", SCOPE,
    ]
    errlog = (folder / "server.log").open("a", encoding="utf-8")
    process = subprocess.Popen(
        command, env={**os.environ, "PSEUDOGATE_TOKEN_KEY": TEST_KEY, **(env or {})}, stderr=errlog, stdout=errlog
    )
    deadline = time.monotonic() + 60
    while True:
        if process.poll() is not None:
            raise RuntimeError(f"serve-http exited: {(folder / 'server.log').read_text(encoding='utf-8')}")
        try:
            if httpx2.get(f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource/mcp").status_code == 200:
                return Served(url, audit, process)
        except httpx2.TransportError:
            pass
        if time.monotonic() > deadline:
            process.terminate()
            raise RuntimeError("serve-http did not start in 60 seconds")
        time.sleep(0.1)


def stop(served: Served) -> None:
    served.process.terminate()
    served.process.wait(timeout=30)


@pytest.fixture(scope="module")
def duckdb_server(idp, demo_duckdb, tmp_path_factory):
    served = serve(idp, tmp_path_factory.mktemp("serve-duckdb"), ["--duckdb", str(demo_duckdb)])
    yield served
    stop(served)


@pytest.fixture(scope="module")
def postgres_server(idp, postgres_demo, tmp_path_factory):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    # The reader's password goes in PGPASSWORD, as the README says, not on the command line.
    settings = conninfo_to_dict(POSTGRES_DSN)
    settings.pop("password", None)
    dsn = make_conninfo(**{**settings, "user": READER_ROLE})
    served = serve(idp, tmp_path_factory.mktemp("serve-postgres"), ["--postgres", dsn], {"PGPASSWORD": READER_PASSWORD})
    yield served
    stop(served)


class MemoryStorage:
    def __init__(self):
        self.tokens = self.client_info = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client_info

    async def set_client_info(self, client_info):
        self.client_info = client_info


def signing_in(url: str, metadata_url: str | None = None) -> httpx2.AsyncClient:
    """An HTTP client that signs in the way an MCP client does: discovery, registration or a
    metadata document, then the authorization code flow with PKCE."""
    redirect: dict[str, str] = {}

    async def open_in_browser(authorization_url: str) -> None:
        # The scratch provider signs its one user in at once and redirects to the callback.
        async with httpx2.AsyncClient() as browser:
            answer = await browser.get(authorization_url)
        assert answer.status_code == 302, answer.text
        redirect.update(parse_qsl(urlsplit(answer.headers["location"]).query))

    async def callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code=redirect["code"], state=redirect.get("state"), iss=redirect.get("iss"))

    metadata = OAuthClientMetadata(
        redirect_uris=[REDIRECT_URI],
        client_name="pseudogate tests",
        grant_types=["authorization_code"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    provider = OAuthClientProvider(url, metadata, MemoryStorage(), open_in_browser, callback, client_metadata_url=metadata_url)
    return httpx2.AsyncClient(auth=provider)


def session(url: str, http: httpx2.AsyncClient, calls: list[tuple[str, dict]]):
    """Connect over Streamable HTTP, list the tools and make the calls."""

    async def run():
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport, client_info=Implementation(name="pseudogate-http-test", version="1.0")) as client:
            tools = (await client.list_tools()).tools
            return tools, [await client.call_tool(name, arguments) for name, arguments in calls]

    return anyio.run(run)


def bearer(token: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})


def text_of(result) -> str:
    return "\n".join(part.text for part in result.content)


def test_a_client_signs_in_by_dynamic_registration_and_gets_tokens(idp, duckdb_server):
    registered = set(idp.clients)
    _, (result,) = session(duckdb_server.url, signing_in(duckdb_server.url), [("run_query", {"sql": TOP_EMAIL_SQL})])

    (client_id,) = set(idp.clients) - registered
    claims = idp.issued[-1]
    assert (claims["client_id"], claims["aud"], claims["scope"]) == (client_id, duckdb_server.url, SCOPE)
    assert not result.is_error
    assert table_rows(text_of(result)) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]


def test_a_client_signs_in_with_a_client_id_metadata_document(idp, duckdb_server):
    registered = set(idp.clients)
    _, (result,) = session(
        duckdb_server.url, signing_in(duckdb_server.url, METADATA_URL), [("run_query", {"sql": TOP_EMAIL_SQL})]
    )

    assert set(idp.clients) == registered  # no registration call
    assert idp.issued[-1]["client_id"] == METADATA_URL
    assert table_rows(text_of(result)) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]


def test_each_tool_has_a_title_and_read_only_closed_world_hints(idp, duckdb_server):
    token = idp.sign(idp.claims("annotations-test", duckdb_server.url, SCOPE))
    tools, _ = session(duckdb_server.url, bearer(token), [])

    assert {tool.name: tool.annotations.title for tool in tools} == {
        "schema": "Show the schema",
        "list_tables": "List tables",
        "describe_table": "Describe a table",
        "run_query": "Run a read-only query",
    }
    assert all(tool.title == tool.annotations.title for tool in tools)
    assert all(tool.annotations.read_only_hint is True for tool in tools)
    assert all(tool.annotations.open_world_hint is False for tool in tools)


def test_the_audit_log_names_the_signed_in_caller(idp, duckdb_server):
    token = idp.sign(idp.claims("audit-test-client", duckdb_server.url, SCOPE))
    session(duckdb_server.url, bearer(token), [("run_query", {"sql": TOP_EMAIL_SQL}), ("describe_table", {"table": "orders"})])

    query, described = duckdb_server.audit_lines()[-2:]
    for line in (query, described):
        assert line["user"] == {
            "subject": scratch_idp.USER["sub"],
            "name": scratch_idp.USER["email"],
            "client_id": "audit-test-client",
        }
        assert line["client"] == "pseudogate-http-test"
    assert (query["tool"], described["tool"]) == ("run_query", "describe_table")


def test_over_http_the_agent_is_told_whoever_runs_the_server_can_reveal_a_token(idp, duckdb_server):
    # Intent, from the review answer on the token lookup part: people who sign in over HTTP have no
    # terminal holding the server's key, so the agent tells them to ask whoever runs the server,
    # not to run pseudogate reveal themselves.
    token = idp.sign(idp.claims("reveal-note-test", duckdb_server.url, SCOPE))

    async def run():
        async with Client(streamable_http_client(duckdb_server.url, http_client=bearer(token))) as client:
            return client.instructions

    instructions = anyio.run(run)
    assert (
        "Whoever runs this server can see the value behind a token by running pseudogate reveal TOKEN in their "
        "own terminal, with its settings; when the user asks who a token is, tell them to ask that person."
    ) in instructions
    assert "in their own terminal, with this server's settings; when they ask" not in instructions


def test_over_http_the_agent_is_told_whoever_runs_the_server_can_get_a_values_token(idp, duckdb_server):
    # Intent, from the roadmap's item on finding the token for a value you know: a filter on a
    # value the user knows is refused, and pseudogate token gives its token. People who sign in
    # over HTTP have no terminal holding the server's key, so the instructions, run_query's
    # description and the refusal name whoever runs the server.
    token = idp.sign(idp.claims("token-note-test", duckdb_server.url, SCOPE))
    typed_filter = f"SELECT id FROM customers WHERE email = '{TOP_CUSTOMER['email']}'"

    async def run():
        async with Client(streamable_http_client(duckdb_server.url, http_client=bearer(token))) as client:
            tools = (await client.list_tools()).tools
            run_query = next(tool.description for tool in tools if tool.name == "run_query")
            return client.instructions, run_query, await client.call_tool("run_query", {"sql": typed_filter})

    instructions, run_query, refusal = anyio.run(run)
    assert (
        "Whoever runs this server can get the token for a value the user already knows by running pseudogate "
        "token KIND, such as pseudogate token EMAIL, in their own terminal."
    ) in instructions
    assert refusal.is_error
    assert text_of(refusal).endswith(
        " Whoever runs this server can get the token for a value the user already knows by running pseudogate "
        "token EMAIL in their own terminal."
    )
    assert (
        "so filter on a token from an earlier result, or the token whoever runs this server gets for a value the "
        "user already knows by running pseudogate token KIND in their own terminal."
    ) in run_query
    assert "The user can get the token" not in instructions
    assert "the token the user gets" not in run_query


def hmac_signed(claims: dict, secret: bytes) -> str:
    """An HS256 token whose secret is the provider's public key, which anyone can read."""

    def part(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = part(json.dumps({"alg": "HS256", "typ": "JWT", "kid": scratch_idp.KEY_ID}).encode())
    body = part(json.dumps(claims).encode())
    return f"{header}.{body}.{part(hmac.new(secret, f'{header}.{body}'.encode(), hashlib.sha256).digest())}"


def unsigned(claims: dict) -> str:
    return jwt.encode(claims, None, algorithm="none", headers={"kid": scratch_idp.KEY_ID})


def test_a_request_without_sign_in_is_refused(idp, duckdb_server):
    url = duckdb_server.url
    good = idp.claims("refusal-test", url, SCOPE)
    public_pem = idp.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    refused = {
        "no token": None,
        "not a token": "not-a-jwt",
        "expired": idp.sign({**good, "iat": good["iat"] - 7200, "exp": good["iat"] - 3600}),
        "for another server": idp.sign({**good, "aud": "https://other.example.test/mcp"}),
        "from another issuer": idp.sign({**good, "iss": "https://other-idp.example.test"}),
        "signed by another key": idp.sign(good, key=scratch_idp.new_key()),
        "unsigned": unsigned(good),
        "HMAC with the public key": hmac_signed(good, public_pem),
        "no subject": idp.sign({name: value for name, value in good.items() if name != "sub"}),
    }
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    initialize = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "raw-http", "version": "1"}},
    }
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_query", "arguments": {"sql": TOP_EMAIL_SQL}}}

    def post(body: dict, token: str | None, extra: dict | None = None) -> httpx2.Response:
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx2.post(url, json=body, headers={**headers, **auth, **(extra or {})})

    # The same tools/call that works with a valid token, in a session that token opened.
    token = idp.sign(good)
    opened = post(initialize, token)
    session_headers = {"Mcp-Session-Id": opened.headers["mcp-session-id"], "MCP-Protocol-Version": "2025-11-25"}
    assert post({"jsonrpc": "2.0", "method": "notifications/initialized"}, token, session_headers).status_code == 202
    assert "EMAIL_" in post(call, token, session_headers).json()["result"]["content"][0]["text"]
    written = len(duckdb_server.audit_lines())

    for why, bad in refused.items():
        answer = post(call, bad, session_headers)
        assert answer.status_code == 401, why
        challenge = answer.headers["www-authenticate"]
        assert challenge.startswith("Bearer "), why
        assert f'resource_metadata="{duckdb_server.origin}/.well-known/oauth-protected-resource/mcp"' in challenge, why

    without_scope = post(call, idp.sign({**good, "scope": "profile"}), session_headers)
    assert without_scope.status_code == 403
    assert 'error="insufficient_scope"' in without_scope.headers["www-authenticate"]
    assert len(duckdb_server.audit_lines()) == written  # no refused request reached a tool

    metadata = httpx2.get(f"{duckdb_server.origin}/.well-known/oauth-protected-resource/mcp").json()
    assert (metadata["resource"], metadata["authorization_servers"]) == (url, [idp.issuer])


def test_a_request_for_another_host_name_is_refused(idp, duckdb_server):
    token = idp.sign(idp.claims("host-test", duckdb_server.url, SCOPE))
    answer = httpx2.post(
        duckdb_server.url,
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Host": "pseudogate.attacker.example",
        },
    )
    assert answer.status_code == 421


@pytest.mark.parametrize("backend", ["duckdb", "postgres"])
def test_the_bypass_set_is_refused_over_http(idp, backend, request):
    served = request.getfixturevalue(f"{backend}_server")
    token = idp.sign(idp.claims("bypass-test", served.url, SCOPE))
    before = len(served.audit_lines())
    _, results = session(served.url, bearer(token), [("run_query", {"sql": case.sql}) for case in CASES])

    assert [case.id for case, result in zip(CASES, results) if not result.is_error] == []
    lines = served.audit_lines()[before:]
    assert [(line["sql"], line["outcome"], line["reason"], line["rewritten_sql"]) for line in lines] == [
        (case.sql, "refused", getattr(case, backend), None) for case in CASES
    ]


def test_serve_http_reads_the_database_from_pseudogate_source(idp, tmp_path):
    # Agent setup: with no source option, the database comes from PSEUDOGATE_SOURCE, here the
    # demo, whose instructions say its data is made up.
    served = serve(idp, tmp_path, [], {"PSEUDOGATE_SOURCE": "demo"})
    token = idp.sign(idp.claims("source-test", served.url, SCOPE))

    async def run():
        async with Client(streamable_http_client(served.url, http_client=bearer(token))) as client:
            return client.instructions, await client.call_tool("run_query", {"sql": TOP_EMAIL_SQL})

    try:
        instructions, result = anyio.run(run)
    finally:
        stop(served)
    assert table_rows(text_of(result)) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]
    assert "The data is made up." in instructions


@pytest.mark.parametrize("missing", [False, True], ids=["no-source", "missing-duckdb-file"])
def test_serve_http_stops_with_one_line_when_it_cannot_open_a_database(idp, tmp_path, missing):
    # Agent setup: a database that cannot be opened stops the server with one line naming the
    # cause and the fix, and no traceback.
    path = tmp_path / "shop.duckdb"
    source = ["--duckdb", str(path)] if missing else []
    env = {name: value for name, value in os.environ.items() if name != "PSEUDOGATE_SOURCE"}
    done = subprocess.run(
        [sys.executable, "-m", "pseudogate", "serve-http", *source,
         "--issuer", idp.issuer, "--public-url", "http://127.0.0.1:8000/mcp"],
        env={**env, "PSEUDOGATE_TOKEN_KEY": TEST_KEY}, capture_output=True, text=True, timeout=120,
    )

    expected = (
        f"pseudogate: the DuckDB file {path} does not exist" if missing
        else "pseudogate: no database is set: pass --duckdb, --sqlite, --postgres, --mysql, --bigquery or --demo, or set PSEUDOGATE_SOURCE"
    )
    assert (done.returncode, done.stdout) == (2, "")
    assert len(done.stderr.splitlines()) == 1, done.stderr
    assert done.stderr.startswith(expected), done.stderr


def test_serve_http_needs_an_identity_provider_and_listens_on_this_machine_by_default(capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["serve-http", "--demo", "--public-url", "http://127.0.0.1:8000/mcp"])
    assert stopped.value.code == 2
    assert "the following arguments are required: --issuer" in capsys.readouterr().err

    args = parse_serve_http_args(["--demo", "--issuer", "https://idp.example.test", "--public-url", "https://p.example.test/mcp"])
    assert args.host == "127.0.0.1"


def test_keys_are_fetched_at_most_once_a_minute_while_the_identity_provider_is_down(monkeypatch):
    """A failed fetch of the provider's keys counts as a try: each fetch holds the lock every
    sign-in waits on, so fetching on every request while the provider is down would stall
    all of them, and anyone could cause it with a token naming a made-up key id."""
    clock = [5000.0]
    monkeypatch.setattr(oauth, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    provider = scratch_idp.ScratchIdP("https://login.example.test")
    fetched = []

    def fetch(url):
        fetched.append(url)
        if len(fetched) > 1:
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        return provider.jwks()

    keys = oauth.Keys(f"{provider.issuer}/jwks", fetch)
    clock[0] += 61
    assert [keys.find("made-up-key-id") for _ in range(3)] == [None] * 3
    assert len(fetched) == 2  # one at startup, one failed refetch

    clock[0] += 3600  # the keys read at startup are now over an hour old
    assert [keys.find(scratch_idp.KEY_ID) is not None for _ in range(3)] == [True] * 3
    assert len(fetched) == 3  # the old keys still check tokens while the provider is down
