"""pseudogate reveal: a person sees the value behind a token in their own terminal.

Intent, from the plan's token lookup part: an agent's answer names people by token, and the
person who asked could not see who that is without writing HMAC SQL. `pseudogate reveal
TOKEN` takes the server's options and key, refuses unless its input and output are a
terminal (an agent's shell tool has none), refuses in PHI mode and without the key, finds the
value with the token computed in the database, keeps query_timeout, and writes one audit line
per lookup with the token, never the value. Each test starts the real command, with stdin and
stdout on a pseudo-terminal as in a person's terminal, or on pipes as in an agent's shell tool.
The byte cap is tested in test_bigquery.py, beside its BigQuery stand-in.
"""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import pytest
import yaml
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token

from pseudogate.cli import _cached_detected_file, parse_reveal_args
from pseudogate.demo import DEMO_CONFIG, build_demo_duckdb

KENJI_EMAIL_TOKEN = expected_token("EMAIL", TOP_CUSTOMER["email"])
NO_TERMINAL = (
    "pseudogate reveal prints real values, so it runs only when its input and output are a terminal: "
    "run it yourself in a terminal, not through an agent's shell tool or a pipe"
)


def environment(**changes) -> dict:
    env = {name: value for name, value in os.environ.items() if not name.startswith("PSEUDOGATE_")}
    env["PSEUDOGATE_TOKEN_KEY"] = TEST_KEY
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def reveal(args: list[str], cwd: Path, *, stdin_terminal=True, stdout_terminal=True, env=None, timeout=120):
    """Run `pseudogate reveal ARGS`; return its exit code, everything it wrote, and the seconds it took.

    stderr always goes to the pseudo-terminal, so a refusal is read the same way in every case.
    """
    master, slave = pty.openpty()
    started = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, "-m", "pseudogate", "reveal", *args],
        stdin=slave if stdin_terminal else subprocess.DEVNULL,
        stdout=slave if stdout_terminal else subprocess.PIPE,
        stderr=slave,
        cwd=cwd,
        env=environment() if env is None else env,
    )
    os.close(slave)
    output = b""
    deadline = started + timeout
    try:
        while True:
            ready, _, _ = select.select([master], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                process.kill()
                raise AssertionError(f"pseudogate reveal ran past {timeout} s")
            try:
                chunk = os.read(master, 4096)
            except OSError:  # Linux reports the closed far end of a pseudo-terminal as EIO
                break
            if not chunk:
                break
            output += chunk
        if process.stdout is not None:
            output += process.stdout.read()
        code = process.wait(timeout)
    finally:
        os.close(master)
        if process.stdout is not None:
            process.stdout.close()
    return code, output.decode("utf-8").replace("\r\n", "\n"), time.monotonic() - started


def test_a_customers_email_token_prints_that_email_in_a_terminal(tmp_path):
    # --demo before the token: --demo takes an optional demo name, and a token is not one.
    code, output, _ = reveal(["--demo", KENJI_EMAIL_TOKEN], tmp_path)
    assert (code, output) == (0, f"{KENJI_EMAIL_TOKEN} = kenji.bauer@example.com (main.customers.email)\n")


@pytest.mark.parametrize(
    "stdin_terminal, stdout_terminal",
    [(False, False), (True, False), (False, True)],
    ids=["agent-shell-tool", "output-piped", "input-piped"],
)
def test_without_a_terminal_on_input_and_output_it_refuses(tmp_path, stdin_terminal, stdout_terminal):
    audit = tmp_path / "audit.jsonl"
    code, output, _ = reveal(
        [KENJI_EMAIL_TOKEN, "--demo", "--audit-log", str(audit)],
        tmp_path,
        stdin_terminal=stdin_terminal,
        stdout_terminal=stdout_terminal,
    )
    assert (code, output) == (2, f"pseudogate: {NO_TERMINAL}\n")
    # The audit log opens only once a lookup is about to run.
    assert not audit.exists()


@pytest.mark.parametrize("source", [["--demo", "clinic"], ["--demo", "--phi"]], ids=["clinic", "phi-option"])
def test_phi_mode_refuses_because_its_stand_ins_last_one_server_run(tmp_path, source):
    code, output, _ = reveal([expected_token("MRN", "CLN-48213"), *source], tmp_path)
    assert (code, output) == (
        2,
        "pseudogate: PHI mode draws a new key and new stand-ins for each server run, so a stand-in or token from "
        "PHI mode cannot be looked up; pseudogate reveal works only for a server in normal mode with a fixed key\n",
    )


def test_without_the_token_key_it_refuses(tmp_path):
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "--demo"], tmp_path, env=environment(PSEUDOGATE_TOKEN_KEY=None))
    assert (code, output) == (
        2,
        "pseudogate: PSEUDOGATE_TOKEN_KEY is not set: set it in this terminal to the key the server uses. A server "
        "without it draws a new key at each start, and its tokens cannot be looked up\n",
    )


def test_a_token_no_column_holds_says_so(tmp_path):
    unknown_email = expected_token("EMAIL", "nobody@example.invalid")
    card = expected_token("CARD", "4111 1111 1111 1111")
    code, output, _ = reveal([unknown_email, card, "--demo"], tmp_path)
    assert (code, output.splitlines()) == (
        1,
        [
            f"{unknown_email}: no column holds it (searched main.customers.email, main.newsletter_signups.email)",
            f"{card}: no column holds it; no column is served as CARD tokens",
        ],
    )


def test_an_argument_that_is_not_a_token_is_refused_before_any_lookup(tmp_path):
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "kenji.bauer@example.com", "--demo"], tmp_path)
    assert (code, output) == (
        2,
        "pseudogate: 'kenji.bauer@example.com' is not a token: a token is its kind, an underscore and 16 hex digits, "
        "such as EMAIL_0123456789abcdef\n",
    )


def test_each_lookup_writes_an_audit_line_with_the_token_and_never_the_value(tmp_path, raw_personal_values):
    audit = tmp_path / "audit.jsonl"
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "--demo", "--audit-log", str(audit)], tmp_path)
    assert code == 0 and TOP_CUSTOMER["email"] in output
    text = audit.read_text(encoding="utf-8")
    (line,) = [json.loads(row) for row in text.splitlines()]
    assert {name: line[name] for name in ("tool", "token", "outcome", "sql", "tables", "columns", "token_kinds", "rows")} == {
        "tool": "reveal",
        "token": KENJI_EMAIL_TOKEN,
        "outcome": "ok",
        "sql": None,
        "tables": ["main.customers"],
        "columns": [{"table": "main.customers", "column": "email", "kind": "EMAIL", "how": "config"}],
        "token_kinds": [],
        "rows": 1,
    }
    assert [value for value in raw_personal_values if value in text] == []


def shop_with_contacts(folder: Path) -> Path:
    """The demo shop with a view whose column, handle, holds emails but matches no name rule."""
    database = build_demo_duckdb(folder / "shop.duckdb")
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE VIEW contacts AS SELECT email AS handle FROM customers")
    return database


def save_handle_as_email(detected: Path) -> None:
    """What the server saves once its value scan finds that handle holds emails."""
    detected.parent.mkdir(parents=True, exist_ok=True)
    detected.write_text(
        yaml.safe_dump(
            {"scanned": {"main.contacts": ["handle"]}, "detected": [{"table": "main.contacts", "column": "handle", "kind": "EMAIL"}]}
        ),
        encoding="utf-8",
    )


def test_a_column_found_by_values_is_searched_as_the_server_saved_it(tmp_path):
    database = shop_with_contacts(tmp_path)
    detected = tmp_path / "pseudogate.detected.yaml"
    save_handle_as_email(detected)
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "--duckdb", str(database), "--detected-file", str(detected)], tmp_path)
    assert (code, output) == (0, f"{KENJI_EMAIL_TOKEN} = kenji.bauer@example.com (main.contacts.handle)\n")


def test_a_column_found_by_values_is_read_from_the_cache_folder_the_server_saved_to(tmp_path, monkeypatch):
    # A server started in a folder it cannot write, as Claude Desktop starts it in /, saves what
    # its value scan found in the user's cache folder, while the person runs reveal in a folder of
    # their own with no saved file.
    database = shop_with_contacts(tmp_path)
    home = {"HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": str(tmp_path / "home" / "cache")}
    for name, value in home.items():
        monkeypatch.setenv(name, value)
    save_handle_as_email(_cached_detected_file(parse_reveal_args([KENJI_EMAIL_TOKEN, "--duckdb", str(database)])))
    own_folder = tmp_path / "own"
    own_folder.mkdir()
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "--duckdb", str(database)], own_folder, env=environment(**home))
    assert (code, output) == (0, f"{KENJI_EMAIL_TOKEN} = kenji.bauer@example.com (main.contacts.handle)\n")


def test_a_lookup_past_the_time_limit_is_stopped(tmp_path):
    # 400 billion rows of demo emails: computing each one's token takes minutes, far past the limit.
    database = build_demo_duckdb(tmp_path / "shop.duckdb")
    with duckdb.connect(str(database)) as con:
        con.execute("CREATE VIEW many_emails AS SELECT c.email FROM customers c, range(10000000000)")
    audit = tmp_path / "audit.jsonl"
    code, output, seconds = reveal(
        [
            expected_token("EMAIL", "nobody@example.invalid"),
            "--duckdb", str(database), "--config", str(DEMO_CONFIG), "--detected-file", str(tmp_path / "none.yaml"),
            "--query-timeout", "0.5", "--audit-log", str(audit),
        ],
        tmp_path,
    )
    assert code == 1
    assert "  main.many_emails.email was not searched: the lookup ran longer than 0.5 s (query_timeout) and was stopped\n" in output
    assert seconds < 30
    reasons = {line["columns"][0]["table"]: line["reason"] for line in map(json.loads, audit.read_text().splitlines())}
    assert reasons["main.many_emails"] == "timeout"


def test_on_postgres_the_database_finds_the_value(tmp_path, postgres_demo):
    code, output, _ = reveal([KENJI_EMAIL_TOKEN, "--postgres", postgres_demo, "--config", str(DEMO_CONFIG)], tmp_path)
    assert (code, output) == (0, f"{KENJI_EMAIL_TOKEN} = kenji.bauer@example.com (public.customers.email)\n")
