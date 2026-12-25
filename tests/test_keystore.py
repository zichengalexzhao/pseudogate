"""pseudogate secret: a connection's token key and database password in the system's secret store.

Intent, from the secret-store part of the approved setup page plan: the token key sat in plain
text in an MCP client's user file and a database password was pasted there by hand, where an
agent's ordinary file read reaches both. `pseudogate secret set|remove|list --connection NAME
[ITEM]` keeps them in the macOS Keychain, Windows Credential Manager, or the Secret Service or
KWallet on Linux, under service pseudogate and account CONNECTION/ITEM. set reads the value with no echo and
refuses unless its input and output are a terminal, so an agent's shell tool cannot run it and
no value is a command argument. remove needs a terminal too, as the review chose, so an agent's
shell tool cannot run it to delete a token key, which cannot be recovered: tokens made with it
then match no new key. list names each item and whether it is set. Where there is no
system store, each command stops with one error, and a secret never goes to a file instead.
Nothing prints, logs or returns a secret, also not in an error.

Every test uses an in-memory keyring backend (tests/memory_keyring.py) and never a real store.
The tests of set, and of remove refusing without a terminal, start the real command in a child
process whose controlling terminal is a pseudo-terminal, with stdin and stdout on it as in a
person's terminal or piped as an agent's shell tool gives them, and type the value once the
prompt shows.
"""

from __future__ import annotations

import fcntl
import getpass
import hashlib
import io
import json
import os
import pty
import select
import subprocess
import sys
import termios
import time
from pathlib import Path

import keyring.core
import pytest
from keyring.backends import chainer, fail
from memory_keyring import MemoryKeyring

from pseudogate import keystore
from pseudogate.cli import parse_secret_args, run_secret

TESTS = Path(__file__).parent
MADE_UP_PASSWORD = "made-up-password-Wq7"
MADE_UP_KEY = "made-up-token-key-0123456789abcdef"
PROMPT = "database-password for connection shop (typing is hidden): "
NO_STORE = (
    "no system secret store is available here: pseudogate keeps secrets only in the macOS Keychain, Windows "
    "Credential Manager or, on Linux, a desktop session's Secret Service or KWallet, and containers and sessions "
    "without a desktop have none. pseudogate never saves a secret to a file or another store instead. Here, keep "
    "PSEUDOGATE_TOKEN_KEY and the database password variable in the environment pseudogate starts with"
)
# The child process: the named in-memory backend, counted as a system store and holding the
# entries given, then the real command line. Afterwards it writes a digest of each entry the
# store holds, never the entry, to a file.
CHILD = """
import hashlib, json, sys
import keyring, memory_keyring
from keyring.backends import fail
from pseudogate import cli, keystore

name, digests, entries, *argv = sys.argv[1:]
backend = fail.Keyring() if name == "none" else getattr(memory_keyring, name)()
for account, value in json.loads(entries).items():
    backend.entries["pseudogate", account] = value
keystore.SYSTEM_STORES["memory_keyring." + type(backend).__name__] = "the test store"
keyring.set_keyring(backend)
try:
    cli.main(argv)
finally:
    entries = getattr(backend, "entries", {})
    with open(digests, "w") as file:
        json.dump({"/".join(key): hashlib.sha256(value.encode()).hexdigest() for key, value in entries.items()}, file)
"""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def controlling_terminal():
    # The pseudo-terminal on stderr becomes the child's controlling terminal, as a person's terminal
    # is, so getpass reads it through /dev/tty and Ctrl-C there interrupts the child. Without this,
    # /dev/tty would be the terminal running the tests.
    os.setsid()
    fcntl.ioctl(2, termios.TIOCSCTTY, 0)


def secret_in_terminal(
    args,
    tmp_path,
    *,
    typed=None,
    backend="MemoryKeyring",
    entries=None,
    stdin_terminal=True,
    stdout_terminal=True,
    controlling=True,
    locale=None,
    timeout=60,
):
    """Run `pseudogate secret ARGS` in a child process whose store holds ``entries`` (account to
    value), and type ``typed`` once the prompt shows: text is followed by Enter, bytes are sent as
    they are. With ``controlling`` false the child has no controlling terminal, so getpass reads
    stdin itself; ``locale`` sets LC_ALL.

    Returns the exit code, every byte it wrote (the pseudo-terminal, which shows anything echoed,
    and piped stdout), and the digests of what the store holds afterwards. With stdin piped,
    ``typed`` is sent down the pipe, as `printf ... | pseudogate secret set` would.
    """
    digests = tmp_path / "digests.json"
    env = {name: value for name, value in os.environ.items() if not name.startswith(("PSEUDOGATE_", "PYTHON_KEYRING"))}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS), env.get("PYTHONPATH")]))
    if locale is not None:
        env["LC_ALL"] = locale
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", CHILD, backend, str(digests), json.dumps(entries or {}), "secret", *args],
        stdin=slave if stdin_terminal else subprocess.PIPE,
        stdout=slave if stdout_terminal else subprocess.PIPE,
        stderr=slave,
        env=env,
        preexec_fn=controlling_terminal if controlling else os.setsid,
    )
    os.close(slave)
    keys = typed if isinstance(typed, bytes) or typed is None else f"{typed}\n".encode()
    if process.stdin is not None:
        try:
            if keys:
                process.stdin.write(keys)
            process.stdin.close()
        except BrokenPipeError:  # it refused and exited before reading
            pass
        typed = None
    output = b""
    deadline = time.monotonic() + timeout
    try:
        while True:
            ready, _, _ = select.select([master], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                process.kill()
                raise AssertionError(f"pseudogate secret ran past {timeout} s")
            try:
                chunk = os.read(master, 4096)
            except OSError:  # Linux reports the closed far end of a pseudo-terminal as EIO
                break
            if not chunk:
                break
            output += chunk
            if typed is not None and output.endswith(b"(typing is hidden): "):
                os.write(master, keys)
                typed = None
        if process.stdout is not None:
            output += process.stdout.read()
        code = process.wait(timeout)
    finally:
        os.close(master)
        if process.stdout is not None:
            process.stdout.close()
    return code, output.decode("utf-8").replace("\r\n", "\n"), json.loads(digests.read_text())


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


def secret(*argv: str, terminal: bool = False) -> tuple[int, str]:
    """Run `pseudogate secret ARGV` in this process, with input and output that are a terminal or
    not, as an agent's shell tool gives; return the exit code and stdout."""
    args, extra = parse_secret_args(list(argv))
    stream = FakeTerminal if terminal else io.StringIO
    stdout = stream()
    return run_secret(args, extra, stream(), stdout), stdout.getvalue()


@pytest.fixture
def store(monkeypatch) -> MemoryKeyring:
    """An in-memory store, counted as a system store for the test."""
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
    return backend


def test_set_saves_what_was_typed_and_no_output_holds_it(tmp_path):
    code, output, saved = secret_in_terminal(["set", "--connection", "shop", "database-password"], tmp_path, typed=MADE_UP_PASSWORD)
    assert (code, output) == (0, f"{PROMPT}\nsaved database-password for connection shop in the test store\n")
    assert saved == {"pseudogate/shop/database-password": digest(MADE_UP_PASSWORD)}


def test_set_again_replaces_the_value_and_warns_that_a_new_token_key_changes_the_tokens(tmp_path):
    new_key = MADE_UP_KEY + "-second"
    code, output, saved = secret_in_terminal(
        ["set", "--connection", "shop", "token-key"], tmp_path, typed=new_key, entries={"shop/token-key": MADE_UP_KEY}
    )
    assert (code, output) == (
        0,
        "token-key for connection shop (typing is hidden): \nreplaced token-key for connection shop in the test store; "
        "tokens made with the earlier key will not match tokens made with another key\n",
    )
    assert saved == {"pseudogate/shop/token-key": digest(new_key)}


WITHOUT_A_TERMINAL = pytest.mark.parametrize(
    "stdin_terminal, stdout_terminal",
    [(False, False), (True, False), (False, True)],
    ids=["agent-shell-tool", "output-piped", "input-piped"],
)


@WITHOUT_A_TERMINAL
def test_set_without_a_terminal_on_input_and_output_refuses_and_reads_nothing(tmp_path, stdin_terminal, stdout_terminal):
    code, output, saved = secret_in_terminal(
        ["set", "--connection", "shop", "database-password"],
        tmp_path,
        typed=MADE_UP_PASSWORD,
        stdin_terminal=stdin_terminal,
        stdout_terminal=stdout_terminal,
    )
    assert (code, output, saved) == (
        2,
        "pseudogate: pseudogate secret set reads a secret, so it runs only when its input and output are a terminal: "
        "run it yourself in a terminal, not through an agent's shell tool or a pipe\n",
        {},
    )


def test_a_store_that_names_the_value_in_its_error_never_shows_it(tmp_path):
    code, output, saved = secret_in_terminal(
        ["set", "--connection", "shop", "database-password"], tmp_path, typed=MADE_UP_PASSWORD, backend="RefusingKeyring"
    )
    assert (code, output, saved) == (
        2,
        f"{PROMPT}\npseudogate: the test store could not save database-password for connection shop: PasswordSetError\n",
        {},
    )


def test_a_token_key_shorter_than_the_server_accepts_is_not_saved(tmp_path):
    code, output, saved = secret_in_terminal(["set", "--connection", "shop", "token-key"], tmp_path, typed="fifteen-bytes!!")
    assert (code, output, saved) == (
        2,
        "token-key for connection shop (typing is hidden): \npseudogate: PSEUDOGATE_TOKEN_KEY must be at least 16 bytes long\n",
        {},
    )


def test_an_empty_answer_saves_nothing(tmp_path):
    code, output, saved = secret_in_terminal(["set", "--connection", "shop", "database-password"], tmp_path, typed="")
    assert (code, output, saved) == (2, f"{PROMPT}\npseudogate: an empty secret is not saved\n", {})


def test_a_typed_value_that_is_not_text_is_refused_without_quoting_any_of_it(tmp_path):
    # 0xe9 alone is not UTF-8; the codec's own error would name that byte and its position.
    code, output, saved = secret_in_terminal(
        ["set", "--connection", "shop", "database-password"], tmp_path, typed=b"made-up\xe9password\n"
    )
    assert (code, output, saved) == (
        2,
        f"{PROMPT}\npseudogate: what was typed could not be read as text, so nothing was saved\n",
        {},
    )


def test_a_token_key_read_through_stdin_that_is_not_text_is_refused_without_quoting_any_of_it(tmp_path):
    # With no controlling terminal getpass reads stdin, which a C locale decodes with
    # surrogateescape: 0xe9 arrives as a character, and encoding the key for the server's length
    # rule would name that character and its position.
    code, output, saved = secret_in_terminal(
        ["set", "--connection", "shop", "token-key"],
        tmp_path,
        typed=b"made-up-token-key-\xe9-0123456789\n",
        controlling=False,
        locale="C",
    )
    assert (code, output, saved) == (
        2,
        "token-key for connection shop (typing is hidden): \n"
        "pseudogate: what was typed could not be read as text, so nothing was saved\n",
        {},
    )


@pytest.mark.parametrize("key", [b"\x04", b"\x03"], ids=["ctrl-d", "ctrl-c"])
def test_ctrl_d_or_ctrl_c_at_the_prompt_saves_nothing(tmp_path, key):
    code, output, saved = secret_in_terminal(["set", "--connection", "shop", "database-password"], tmp_path, typed=key)
    assert (code, output, saved) == (2, f"{PROMPT}\npseudogate: stopped at the prompt, so nothing was saved\n", {})


def test_a_terminal_that_cannot_hide_typing_is_refused_before_anything_is_read(store, monkeypatch, caplog, capsys):
    # Where getpass can turn echo off on neither /dev/tty nor stdin, as on Windows when stdin is
    # not the console, it calls its fallback, which warns and then reads with echo on.
    monkeypatch.setattr(getpass, "getpass", lambda prompt: getpass.fallback_getpass(prompt))
    monkeypatch.setattr(sys, "stdin", io.StringIO(MADE_UP_PASSWORD + "\n"))
    args, extra = parse_secret_args(["set", "--connection", "shop", "database-password"])
    assert run_secret(args, extra, FakeTerminal(), FakeTerminal()) == 2
    assert (store.entries, caplog.messages, capsys.readouterr().err) == (
        {},
        ["this terminal cannot hide what is typed, so the secret was not read. Nothing was saved"],
        "",
    )
    assert sys.stdin.read() == MADE_UP_PASSWORD + "\n"


def test_without_a_system_store_set_stops_before_asking_for_the_value(tmp_path):
    code, output, saved = secret_in_terminal(["set", "--connection", "shop", "database-password"], tmp_path, typed=MADE_UP_PASSWORD, backend="none")
    assert (code, output, saved) == (2, f"pseudogate: {NO_STORE}\n", {})


@pytest.mark.parametrize("command", [["list", "--connection", "shop"], ["remove", "--connection", "shop", "token-key"]])
def test_without_a_system_store_list_and_remove_stop_with_one_error(monkeypatch, caplog, command):
    # keyring's own choice where it finds no store, as on Linux without a desktop session.
    monkeypatch.setattr(keyring.core, "_keyring_backend", fail.Keyring())
    code, output = secret(*command, terminal=True)
    assert (code, output, caplog.messages) == (2, "", [NO_STORE])


def test_a_value_on_the_command_line_is_refused_without_repeating_it(store, caplog):
    code, output = secret("set", "--connection", "shop", "database-password", MADE_UP_PASSWORD)
    assert (code, output, store.entries) == (2, "", {})
    assert caplog.messages == [
        "pseudogate secret set takes only --connection NAME and an item; a secret is never given on the command line, "
        "where shell history and an agent's transcript keep it, so set reads it from the terminal. Nothing was changed"
    ]


def test_a_mistyped_item_or_connection_is_refused_without_repeating_it(store, caplog):
    assert secret("remove", "--connection", "shop", MADE_UP_PASSWORD, terminal=True) == (2, "")
    assert secret("list", "--connection", MADE_UP_PASSWORD + "/x") == (2, "")
    assert caplog.messages == [
        "the item must be token-key or database-password",
        "a connection name must be letters, digits, hyphens or underscores",
    ]


def test_list_names_each_item_and_whether_it_is_set_never_its_value(store, caplog):
    keystore.save("shop", "database-password", MADE_UP_PASSWORD)
    assert secret("list", "--connection", "shop") == (
        0,
        "connection shop in the test store\ntoken-key          not set\ndatabase-password  set\n",
    )
    assert secret("list", "--connection", "shop", "database-password") == (
        0,
        "connection shop in the test store\ndatabase-password  set\n",
    )
    assert caplog.messages == []


def test_remove_deletes_the_item_and_a_second_remove_says_it_was_not_set(store):
    keystore.save("shop", "token-key", MADE_UP_KEY)
    keystore.save("shop", "database-password", MADE_UP_PASSWORD)
    assert secret("remove", "--connection", "shop", "token-key", terminal=True) == (
        0,
        "removed token-key for connection shop from the test store; tokens made with the earlier key will not match "
        "tokens made with another key\n",
    )
    assert secret("remove", "--connection", "shop", "token-key", terminal=True) == (
        1,
        "token-key for connection shop is not set in the test store; nothing was removed\n",
    )
    assert store.entries == {("pseudogate", "shop/database-password"): MADE_UP_PASSWORD}


@WITHOUT_A_TERMINAL
def test_remove_without_a_terminal_refuses_and_deletes_nothing(tmp_path, stdin_terminal, stdout_terminal):
    code, output, saved = secret_in_terminal(
        ["remove", "--connection", "shop", "token-key"],
        tmp_path,
        entries={"shop/token-key": MADE_UP_KEY},
        stdin_terminal=stdin_terminal,
        stdout_terminal=stdout_terminal,
    )
    assert (code, output, saved) == (
        2,
        "pseudogate: pseudogate secret remove deletes a secret for good, so it runs only when its input and output "
        "are a terminal: run it yourself in a terminal, not through an agent's shell tool or a pipe\n",
        {"pseudogate/shop/token-key": digest(MADE_UP_KEY)},
    )


def test_each_secret_is_kept_under_service_pseudogate_and_account_connection_slash_item(store):
    keystore.save("shop", "token-key", MADE_UP_KEY)
    keystore.save("clinic-replica", "database-password", MADE_UP_PASSWORD)
    assert store.entries == {
        ("pseudogate", "shop/token-key"): MADE_UP_KEY,
        ("pseudogate", "clinic-replica/database-password"): MADE_UP_PASSWORD,
    }
    assert (keystore.read("shop", "token-key"), keystore.read("shop", "database-password")) == (MADE_UP_KEY, None)
    assert (keystore.delete("shop", "token-key"), keystore.delete("shop", "token-key")) == (True, False)


class AsciiOnlyStore(MemoryKeyring):
    """A store whose backend encodes the value as ASCII; the codec's error names a character of it."""

    def set_password(self, service, username, password):
        super().set_password(service, username, password.encode("ascii").decode())


def test_a_store_error_from_a_text_codec_gives_only_its_class(monkeypatch):
    backend = AsciiOnlyStore()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "test_keystore.AsciiOnlyStore", "the test store")
    monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
    with pytest.raises(keystore.StoreError) as refused:
        keystore.save("shop", "database-password", "made-up-pässword")
    assert str(refused.value) == "the test store could not save database-password for connection shop: UnicodeEncodeError"
    assert backend.entries == {}


class PlainFileStandIn(MemoryKeyring):
    """Not counted as a system store, like keyrings.alt's plain-text file backend, which keyring
    picks by itself where that package is installed and no system store runs."""


def test_a_backend_that_is_not_a_system_store_is_refused_and_written_nothing(monkeypatch):
    plain = PlainFileStandIn()
    monkeypatch.setattr(keyring.core, "_keyring_backend", plain)
    with pytest.raises(keystore.StoreError) as refused:
        keystore.save("shop", "database-password", MADE_UP_PASSWORD)
    assert str(refused.value) == (
        "keyring would use test_keystore.PlainFileStandIn, which is not a system secret store: pseudogate keeps secrets "
        "only in the macOS Keychain, Windows Credential Manager or, on Linux, a desktop session's Secret Service or "
        "KWallet. pseudogate never saves a secret to a file or another store instead. Here, keep PSEUDOGATE_TOKEN_KEY "
        "and the database password variable in the environment pseudogate starts with"
    )
    assert plain.entries == {}


def test_a_chain_of_backends_is_narrowed_to_its_system_store(store, monkeypatch):
    # keyring chains every backend it finds when there are several, such as the Secret Service and
    # keyrings.alt's plain-text file on a Debian desktop. Writes go only to the system store, and
    # reads never find a copy in the other backend, even one listed first.
    plain = PlainFileStandIn()
    plain.entries[("pseudogate", "shop/token-key")] = "an older copy in a plain file"
    monkeypatch.setattr(chainer.ChainerBackend, "backends", [plain, store])
    monkeypatch.setattr(keyring.core, "_keyring_backend", chainer.ChainerBackend())
    assert keystore.read("shop", "token-key") is None
    keystore.save("shop", "database-password", MADE_UP_PASSWORD)
    assert store.entries == {("pseudogate", "shop/database-password"): MADE_UP_PASSWORD}
    assert plain.entries == {("pseudogate", "shop/token-key"): "an older copy in a plain file"}
