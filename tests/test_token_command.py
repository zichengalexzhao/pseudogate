"""pseudogate token: a person gets the token of a value they already know, in their own terminal.

Intent, from the roadmap's 0.5 item "finding the token for a value you know, in the terminal,
without writing HMAC SQL": a support ticket names a customer by email, a filter on that email is
refused because the column comes back as tokens, and nothing gave the person the token to filter
by. `pseudogate token KIND [VALUE...]` prints the token each value has under the server's key,
equal to what a query returns for that stored value. Like reveal, it runs only when its input and
output are a terminal (an agent's shell tool has none), refuses in PHI mode and without the key,
reads values from arguments or a prompt, and writes one audit line with the kind and the count,
never a value. The typed-filter refusal says the user can run it, where it works. Each command
test starts the real command, with stdin and stdout on a pseudo-terminal or on pipes.
"""

from __future__ import annotations

import json

import pytest
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token, open_gateway, table_rows
from terminal import environment, run

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.demo import DEMO_CONFIGS
from pseudogate.gateway import GatewayError
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite

KENJI = TOP_CUSTOMER["email"]
# Customer 3 of the demo shop, typed from src/pseudogate/demo/shop.sql.
MO = "mo.mensah@example.net"
NO_TERMINAL = (
    "pseudogate token turns values into tokens a query can filter on, so it runs only when its input and output "
    "are a terminal: run it yourself in a terminal, not through an agent's shell tool or a pipe"
)
PROMPT = "EMAIL value (an empty line ends): "


def token(args: list[str], cwd, **options):
    return run(["token", *args], cwd, **options)


def test_the_token_printed_for_a_customers_email_is_the_one_a_query_returns_and_filters_on(
    tmp_path, shop_source, monkeypatch
):
    code, output, _ = token(["EMAIL", KENJI], tmp_path)
    assert code == 0
    printed, shown_value = output.removesuffix("\n").split(" = ")
    assert shown_value == KENJI

    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        ((stored,),) = table_rows(gateway.run_query(f"SELECT email FROM customers WHERE id = {TOP_CUSTOMER['id']}"))
        found = table_rows(gateway.run_query(f"SELECT id, email FROM customers WHERE email = '{printed}'"))
    finally:
        gateway.backend.close()
    assert printed == stored
    assert found == [[str(TOP_CUSTOMER["id"]), printed]]


def test_values_typed_at_the_prompt_get_their_tokens_without_sitting_on_the_command_line(tmp_path):
    code, output, _ = token(["EMAIL"], tmp_path, prompt=PROMPT, typed=[KENJI, MO, ""])
    assert (code, output) == (
        0,
        f"{PROMPT}{KENJI}\n{PROMPT}{MO}\n{PROMPT}\n"
        f"{expected_token('EMAIL', KENJI)} = {KENJI}\n{expected_token('EMAIL', MO)} = {MO}\n",
    )


@pytest.mark.parametrize(
    "stdin_terminal, stdout_terminal",
    [(False, False), (True, False), (False, True)],
    ids=["agent-shell-tool", "output-piped", "input-piped"],
)
def test_without_a_terminal_on_input_and_output_it_refuses(tmp_path, stdin_terminal, stdout_terminal):
    audit = tmp_path / "audit.jsonl"
    code, output, _ = token(
        ["EMAIL", KENJI, "--audit-log", str(audit)],
        tmp_path,
        stdin_terminal=stdin_terminal,
        stdout_terminal=stdout_terminal,
    )
    assert (code, output) == (2, f"pseudogate: {NO_TERMINAL}\n")
    assert not audit.exists()


@pytest.mark.parametrize(
    "options, settings",
    [
        (["--demo", "clinic"], {}),
        (["--demo", "--phi"], {}),
        (["--phi"], {}),
        ([], {"PSEUDOGATE_CONFIG": str(DEMO_CONFIGS["clinic"])}),
    ],
    ids=["clinic", "demo-phi-option", "phi-option", "phi-config-from-environment"],
)
def test_phi_mode_refuses_because_its_key_and_stand_ins_last_one_server_run(tmp_path, options, settings):
    code, output, _ = token(["EMAIL", "zephyrine.q@example.org", *options], tmp_path, env=environment(**settings))
    assert (code, output) == (
        2,
        "pseudogate: PHI mode draws a new key and new stand-ins for each server run, so no token or stand-in can be "
        "worked out outside the server; pseudogate token works only for a server in normal mode with a fixed key\n",
    )


def test_without_the_token_key_it_refuses(tmp_path):
    code, output, _ = token(["EMAIL", KENJI], tmp_path, env=environment(PSEUDOGATE_TOKEN_KEY=None))
    assert (code, output) == (
        2,
        "pseudogate: PSEUDOGATE_TOKEN_KEY is not set: set it in this terminal to the key the server uses, or give "
        "the server's --connection when it reads its key from the system's secret store. A server without a key "
        "draws a new key at each start, so no token of its can be worked out\n",
    )


def test_the_audit_line_names_the_kind_and_the_count_and_never_a_value_or_the_key(tmp_path, raw_personal_values):
    audit = tmp_path / "audit.jsonl"
    code, output, _ = token(["EMAIL", KENJI, MO, "--audit-log", str(audit)], tmp_path)
    assert code == 0 and expected_token("EMAIL", MO) in output
    text = audit.read_text(encoding="utf-8")
    (line,) = [json.loads(row) for row in text.splitlines()]
    assert {name: line[name] for name in ("tool", "outcome", "sql", "token_kinds", "rows")} == {
        "tool": "token",
        "outcome": "ok",
        "sql": None,
        "token_kinds": ["EMAIL"],
        "rows": 2,
    }
    assert [value for value in raw_personal_values if value in text] == []
    assert [token for token in (expected_token("EMAIL", KENJI), expected_token("EMAIL", MO)) if token in text] == []
    assert TEST_KEY not in text + output


def test_an_audit_log_it_cannot_open_withholds_every_token(tmp_path):
    audit = tmp_path / "missing" / "audit.jsonl"
    code, output, _ = token(["EMAIL", KENJI, "--audit-log", str(audit)], tmp_path)
    assert code == 2
    assert output.startswith(f"pseudogate: audit_log: could not open {audit}")
    assert expected_token("EMAIL", KENJI) not in output


TOKEN_FACT = (
    "The user can get the token for a value they already know by running pseudogate token {kind} in their own terminal."
)


def typed_filter_refusal(gateway, where: str) -> str:
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(f"SELECT c.id FROM customers c WHERE {where}")
    assert refused.value.reason == "typed-filter"
    return str(refused.value)


@pytest.fixture
def keyed_gateway(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.mark.parametrize(
    "where, kind",
    [
        ("email = 'kenji.bauer@example.com'", "EMAIL"),
        ("'kenji.bauer@example.com' = c.email", "EMAIL"),
        ("email IN ('kenji.bauer@example.com', 'mo.mensah@example.net')", "EMAIL"),
        ("email <> 'kenji.bauer@example.com'", "EMAIL"),
        ("birth_date = '1983-08-11'", "DATE"),
        ("coalesce(email, '') = 'kenji.bauer@example.com'", "EMAIL"),
        ("CAST(email AS VARCHAR) = 'kenji.bauer@example.com'", "EMAIL"),
    ],
)
def test_a_refused_equality_on_a_typed_value_says_the_user_can_get_its_token(keyed_gateway, where, kind):
    assert typed_filter_refusal(keyed_gateway, where).endswith(" " + TOKEN_FACT.format(kind=kind))


@pytest.mark.parametrize(
    "where",
    [
        "email LIKE '%@example.com'",
        "full_name > 'M'",
        "birth_date BETWEEN '1980-01-01' AND '1990-01-01'",
        "split_part(email, '@', 2) = 'example.com'",
        "substr(email, 1, 5) = 'kenji'",
    ],
)
def test_a_refused_range_or_pattern_says_nothing_of_pseudogate_token(keyed_gateway, where):
    # A token matches only the whole value it was made from, so it cannot serve a range, a pattern
    # or an equality on a piece of the value, while an equality on the same server gets the line.
    assert TOKEN_FACT.format(kind="EMAIL") in typed_filter_refusal(keyed_gateway, f"email = '{KENJI}'")
    assert "pseudogate token" not in typed_filter_refusal(keyed_gateway, where)


def test_a_server_without_a_fixed_key_says_nothing_of_pseudogate_token(keyed_gateway, demo_duckdb, monkeypatch):
    # Without PSEUDOGATE_TOKEN_KEY the server draws its own key at each start, which no terminal
    # holds; an empty one counts as unset. The same refusal from a server with a key has the line.
    unkeyed = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch, key="")
    try:
        assert unkeyed.random_key
        unkeyed_refusal = typed_filter_refusal(unkeyed, f"email = '{KENJI}'")
    finally:
        unkeyed.backend.close()
    assert TOKEN_FACT.format(kind="EMAIL") in typed_filter_refusal(keyed_gateway, f"email = '{KENJI}'")
    assert "pseudogate token" not in unkeyed_refusal


# The customers table as a Postgres server reads it. A refusal in the rewrite comes before any
# query, so no database is needed.
POSTGRES_CUSTOMERS = Catalog(
    "postgres",
    [Table("public", "customers", [Column("id", "integer"), Column("email", "text", kind="EMAIL")])],
    search_schemas=["public"],
)


def test_an_equality_on_a_cast_that_cuts_the_token_says_nothing_of_pseudogate_token():
    # Postgres cuts a value cast to VARCHAR(5) to five characters with no error, so no whole token
    # can match it; a cast that keeps every character still can.
    def refusal(sql: str) -> Refused:
        with pytest.raises(Refused) as refused:
            rewrite(sql, POSTGRES_CUSTOMERS, max_rows=10)
        return refused.value

    cut = refusal("SELECT id FROM customers WHERE CAST(email AS VARCHAR(5)) = 'kenji'")
    kept = refusal(f"SELECT id FROM customers WHERE CAST(email AS VARCHAR(255)) = '{KENJI}'")
    assert (cut.reason, cut.token_kind) == ("typed-filter", None)
    assert (kept.reason, kept.token_kind) == ("typed-filter", "EMAIL")
