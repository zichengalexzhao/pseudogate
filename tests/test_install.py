"""pseudogate install writes a user-level client entry and prints one next step.

Intent: the approved install-command part. The command writes a Claude Code, Codex or
Gemini CLI user entry for the demo, a DuckDB file or Postgres, with absolute paths,
passes --python 3.12 when the postgres extra is needed, generates a token key that is
not printed, runs check, and prints the one next step for that client, including that
a new session is required. A database password is not written into the client file or
the shell. The new-session sentence is also in For AI agents and llms.txt. The MySQL setup
work adds a MySQL source, started with --python 3.12 and the mysql extra.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import duckdb
import pytest
from conftest import MYSQL_READER

from pseudogate.cli import main

ROOT = Path(__file__).resolve().parent.parent
NEW_SESSION = (
    "A client does not load a server added during the session that added it. "
    "Start a new session."
)
CLIENT_FILES = {
    "claude-code": Path(".claude.json"),
    "codex": Path(".codex") / "config.toml",
    "gemini": Path(".gemini") / "settings.json",
}
DEMO_NAME = "Ana Farah"  # made-up customer in src/pseudogate/demo/shop.sql
PASSWORD = "s3cret-pass"


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uvx = bindir / "uvx"
    uvx.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uvx.chmod(0o755)
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.delenv("PGPASSFILE", raising=False)
    monkeypatch.delenv("MYSQL_PWD", raising=False)
    monkeypatch.delenv("PSEUDOGATE_TOKEN_KEY", raising=False)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return folder


def install(capsys, *args: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as finished:
        main(["install", *args])
    captured = capsys.readouterr()
    return finished.value.code, captured.out, captured.err


def entry(home: Path, client: str) -> dict:
    path = home / CLIENT_FILES[client]
    text = path.read_text(encoding="utf-8")
    if client == "codex":
        return tomllib.loads(text)["mcp_servers"]
    return json.loads(text)["mcpServers"]


def server(home: Path, client: str, name: str) -> dict:
    return entry(home, client)[name]


@pytest.mark.parametrize("client", ["claude-code", "codex", "gemini"])
def test_each_client_saves_an_absolute_command_for_a_relative_duckdb_path(home, capsys, client):
    database = Path.cwd() / "shop.duckdb"
    duckdb.connect(str(database)).close()
    install(capsys, "--client", client, "--duckdb", "shop.duckdb")
    saved = server(home, client, "pseudogate-duckdb")
    assert Path(saved["command"]).is_absolute()
    args = saved["args"]
    assert args[args.index("--duckdb") + 1] == str(database.resolve())
    assert "shop.duckdb" not in args


def test_every_entry_passes_python_312(home, capsys):
    code, out, _ = install(capsys, "--client", "gemini", "--postgres", "postgresql://reader@127.0.0.1:1/shop?connect_timeout=2")
    saved = server(home, "gemini", "pseudogate-postgres")
    assert saved["args"][:4] == ["--python", "3.12", "--from", "pseudogate[postgres]"]
    assert code == 1
    assert NEW_SESSION in out
    code, _, _ = install(capsys, "--client", "gemini", "--demo")
    demo = server(home, "gemini", "pseudogate")
    assert demo["args"] == ["--python", "3.12", "pseudogate", "--demo"]
    assert code == 0


def test_a_rerun_over_a_duckdb_entry_saved_before_the_python_pin_keeps_its_settings(home, capsys):
    database = Path.cwd() / "shop.duckdb"
    duckdb.connect(str(database)).close()
    install(capsys, "--client", "gemini", "--duckdb", "shop.duckdb")
    path = home / ".gemini" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    saved = data["mcpServers"]["pseudogate-duckdb"]
    saved["args"] = ["pseudogate", "--duckdb", str(database.resolve())]
    saved["env"]["MINE"] = "kept"
    path.write_text(json.dumps(data), encoding="utf-8")
    _, out, _ = install(capsys, "--client", "gemini", "--duckdb", "shop.duckdb")
    now = server(home, "gemini", "pseudogate-duckdb")
    assert now["args"][:3] == ["--python", "3.12", "pseudogate"]
    assert now["env"]["MINE"] == "kept"
    assert "replaced" not in out


def test_the_token_key_is_written_and_absent_from_the_transcript(home, capsys, caplog):
    code, out, err = install(capsys, "--client", "codex", "--demo")
    saved = server(home, "codex", "pseudogate")
    key = saved["env"]["PSEUDOGATE_TOKEN_KEY"]
    assert len(key.encode()) >= 16
    assert key not in out + err + caplog.text
    assert "PSEUDOGATE_TOKEN_KEY is set" in out
    assert code == 0
    again, out2, err2 = install(capsys, "--client", "codex", "--demo")
    assert server(home, "codex", "pseudogate")["env"]["PSEUDOGATE_TOKEN_KEY"] == key
    assert key not in out2 + err2 + caplog.text
    assert again == 0


def test_a_password_in_the_address_is_refused_and_not_printed(home, capsys, caplog):
    code, out, err = install(
        capsys, "--client", "claude-code", "--postgres", f"postgresql://reader:{PASSWORD}@127.0.0.1:1/shop",
    )
    logged = err + caplog.text
    assert code == 2
    assert not (home / ".claude.json").exists()
    assert PASSWORD not in out
    assert PASSWORD not in logged
    assert "password" in logged.lower()


def test_a_password_in_the_environment_is_not_copied_into_the_client_file(home, monkeypatch, capsys, caplog):
    monkeypatch.setenv("PGPASSWORD", PASSWORD)
    code, out, err = install(capsys, "--client", "claude-code", "--postgres", "postgresql://reader@127.0.0.1:1/shop?connect_timeout=2")
    text = (home / ".claude.json").read_text(encoding="utf-8")
    assert "PGPASSWORD" not in text
    assert PASSWORD not in text
    assert PASSWORD not in out + err + caplog.text
    assert code == 1
    assert os.environ["PGPASSWORD"] == PASSWORD


def test_the_printed_step_names_one_action_for_each_client(home, capsys):
    expected = {
        "claude-code": "Start a new Claude Code session.",
        "codex": "Start a new Codex session.",
        "gemini": "Start a new Gemini CLI session.",
    }
    seen = []
    for client, action in expected.items():
        _, out, _ = install(capsys, "--client", client, "--demo")
        step = [line for line in out.splitlines() if line.startswith("next:")]
        assert step == [f"next: {action} {NEW_SESSION}"]
        seen.append(step[0])
    assert len(set(seen)) == 3


def test_install_runs_check_on_the_demo_and_prints_no_shop_value(home, capsys):
    code, out, err = install(capsys, "--client", "claude-code", "--demo")
    assert code == 0
    assert "ok      source: the demo shop" in out
    assert "ready:" in out
    assert DEMO_NAME not in out + err
    assert "ana.farah@example.com" not in out + err
    saved = server(home, "claude-code", "pseudogate")
    assert saved["type"] == "stdio"
    assert saved["args"] == ["--python", "3.12", "pseudogate", "--demo"]


def test_a_relative_config_path_is_saved_absolute(home, capsys):
    config = Path.cwd() / "pseudogate.yaml"
    config.write_text("personal: {}\n", encoding="utf-8")
    install(capsys, "--client", "codex", "--demo", "--config", "pseudogate.yaml")
    args = server(home, "codex", "pseudogate")["args"]
    assert args[args.index("--config") + 1] == str(config.resolve())
    assert "pseudogate.yaml" not in args


def test_an_existing_server_and_comment_are_kept(home, capsys):
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '# kept comment\nmodel = "kept"\n\n[mcp_servers.other]\ncommand = "other"\n',
        encoding="utf-8",
    )
    install(capsys, "--client", "codex", "--demo")
    text = path.read_text(encoding="utf-8")
    assert "# kept comment" in text
    assert 'model = "kept"' in text
    data = tomllib.loads(text)
    assert data["mcp_servers"]["other"]["command"] == "other"
    assert data["mcp_servers"]["pseudogate"]["args"] == ["--python", "3.12", "pseudogate", "--demo"]


def test_claude_keeps_other_keys_in_the_user_file(home, capsys):
    path = home / ".claude.json"
    path.write_text(json.dumps({"machineID": "kept", "mcpServers": {"other": {"command": "other"}}}), encoding="utf-8")
    install(capsys, "--client", "claude-code", "--demo")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["machineID"] == "kept"
    assert data["mcpServers"]["other"]["command"] == "other"
    assert data["mcpServers"]["pseudogate"]["command"]


def test_the_new_session_sentence_is_in_for_ai_agents_and_llms_txt():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## For AI agents"):readme.index("## Where the gateway stops")]
    llms = (ROOT / "site" / "llms.txt").read_text(encoding="utf-8")
    assert NEW_SESSION in section
    assert NEW_SESSION in llms


def test_missing_uvx_writes_nothing(home, monkeypatch, capsys, caplog):
    monkeypatch.setenv("PATH", str(home))
    code, _, err = install(capsys, "--client", "gemini", "--demo")
    assert code == 2
    assert not (home / ".gemini" / "settings.json").exists()
    assert "uvx" in err + caplog.text


CLOSED_PORT = "postgresql://reader@127.0.0.1:1/shop?connect_timeout=2"


def password_line(driver_text: str) -> str:
    """The line check prints for a Postgres sign-in failure, from source.py's own explanation of it."""
    from pseudogate.source import Source, explain

    driver_error = type("OperationalError", (Exception,), {"__module__": "psycopg.errors"})
    return explain(driver_error(driver_text), Source("postgres", CLOSED_PORT, "--postgres"), {})


ASKED_FOR_PASSWORD = [
    "connection failed: fe_sendauth: no password supplied",
    'connection failed: FATAL:  password authentication failed for user "reader"',
]


def stub_check(monkeypatch, line: str | None):
    """Replace check with a report that holds one database problem, and record the process environment it ran in."""
    from pseudogate.check import Report

    seen = {}

    def run_check(args, environ, folder, home):
        seen["pgpassword"] = os.environ.get("PGPASSWORD")
        seen["passed"] = environ.get("PGPASSWORD")
        report = Report()
        if line:
            report.add("problem", "database", line)
        return report

    monkeypatch.setattr("pseudogate.cli.run_check", run_check)
    return seen


@pytest.mark.parametrize("client,file", [
    ("claude-code", "~/.claude.json"), ("codex", "~/.codex/config.toml"), ("gemini", "~/.gemini/settings.json"),
])
@pytest.mark.parametrize("driver_text", ASKED_FOR_PASSWORD)
def test_the_password_step_names_the_clients_own_file_when_postgres_asks_for_one(home, capsys, monkeypatch, client, file, driver_text):
    stub_check(monkeypatch, password_line(driver_text))
    _, out, _ = install(capsys, "--client", client, "--postgres", CLOSED_PORT)
    step = [line for line in out.splitlines() if line.startswith("next:")][0]
    assert step.startswith("next: Add PGPASSWORD to the env of the pseudogate-postgres")
    assert f"({file})" in step
    assert "user settings, then" not in step.replace("Gemini CLI user settings (", "")


def test_no_password_step_when_postgres_did_not_ask_for_one(home, capsys):
    _, out, _ = install(capsys, "--client", "claude-code", "--postgres", CLOSED_PORT)
    assert "cannot reach Postgres" in out
    assert "PGPASSWORD" not in out


def test_check_runs_without_the_shells_password_and_the_shell_keeps_it(home, capsys, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", PASSWORD)
    seen = stub_check(monkeypatch, None)
    install(capsys, "--client", "gemini", "--postgres", CLOSED_PORT)
    assert seen == {"pgpassword": None, "passed": None}
    assert os.environ["PGPASSWORD"] == PASSWORD


def test_install_checks_the_entry_without_the_shell_connection_name(home, capsys, monkeypatch, postgres_demo):
    """The approved install migration is separate: this entry must not depend on a shell-only name."""
    import keyring.core
    from conftest import READER_PASSWORD
    from memory_keyring import MemoryKeyring
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from pseudogate import keystore

    params = conninfo_to_dict(postgres_demo)
    params.pop("password")
    backend = MemoryKeyring()
    backend.set_password(keystore.SERVICE, "shop/database-password", READER_PASSWORD)
    seen = []
    get_password = backend.get_password

    def read(service, username):
        seen.append(username)
        return get_password(service, username)

    monkeypatch.setattr(backend, "get_password", read)
    monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setenv("PSEUDOGATE_CONNECTION", "shop")
    code, out, _ = install(capsys, "--client", "gemini", "--postgres", make_conninfo(**params))
    assert code == 1
    assert "asks role" in out and "for a password and none is set" in out
    assert "next: Add PGPASSWORD to the env of the pseudogate-postgres" in out
    assert seen == []
    assert "--connection" not in server(home, "gemini", "pseudogate-postgres")["args"]


def test_the_saved_command_is_the_path_entry_not_what_a_symlink_points_to(home, tmp_path, monkeypatch, capsys):
    versioned = tmp_path / "Cellar" / "uv" / "0.5" / "bin"
    versioned.mkdir(parents=True)
    real = versioned / "uvx"
    real.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real.chmod(0o755)
    stable = tmp_path / "stable"
    stable.mkdir()
    (stable / "uvx").symlink_to(real)
    monkeypatch.setenv("PATH", str(stable))
    install(capsys, "--client", "gemini", "--demo")
    assert server(home, "gemini", "pseudogate")["command"] == str(stable / "uvx")


def test_a_symlinked_config_file_stays_a_link(home, tmp_path, capsys):
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    link = home / ".gemini" / "settings.json"
    link.parent.mkdir()
    link.symlink_to(target)
    install(capsys, "--client", "gemini", "--demo")
    assert link.is_symlink()
    assert "pseudogate" in json.loads(target.read_text(encoding="utf-8"))["mcpServers"]


def test_a_rerun_for_the_same_database_keeps_a_password_the_user_added(home, capsys):
    install(capsys, "--client", "claude-code", "--postgres", CLOSED_PORT)
    path = home / ".claude.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["pseudogate-postgres"]["env"]["PGPASSWORD"] = PASSWORD
    path.write_text(json.dumps(data), encoding="utf-8")
    install(capsys, "--client", "claude-code", "--postgres", CLOSED_PORT)
    assert server(home, "claude-code", "pseudogate-postgres")["env"]["PGPASSWORD"] == PASSWORD


@pytest.mark.parametrize("client", ["claude-code", "codex", "gemini"])
def test_a_second_postgres_database_does_not_inherit_the_first_ones_password(home, capsys, client):
    install(capsys, "--client", client, "--postgres", CLOSED_PORT)
    if client == "codex":
        path = home / ".codex" / "config.toml"
        path.write_text(path.read_text(encoding="utf-8") + f'PGPASSWORD = "{PASSWORD}"\n', encoding="utf-8")
    else:
        path = home / CLIENT_FILES[client]
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"]["pseudogate-postgres"]["env"]["PGPASSWORD"] = PASSWORD
        path.write_text(json.dumps(data), encoding="utf-8")
    key = server(home, client, "pseudogate-postgres")["env"]["PSEUDOGATE_TOKEN_KEY"]
    _, out, _ = install(capsys, "--client", client, "--postgres", "postgresql://reader@127.0.0.1:2/other?connect_timeout=2")
    env = server(home, client, "pseudogate-postgres")["env"]
    assert "PGPASSWORD" not in env
    assert env["PSEUDOGATE_TOKEN_KEY"] == key
    assert "replaced an entry for another database" in out
    assert PASSWORD not in out


@pytest.mark.parametrize("client", ["claude-code", "codex", "gemini"])
def test_an_existing_client_file_keeps_everything_else(home, capsys, client):
    path = home / CLIENT_FILES[client]
    path.parent.mkdir(exist_ok=True)
    if client == "codex":
        path.write_text('# my notes\nmodel = "kept"\n[mcp_servers.other]\ncommand = "other"\n[mcp_servers.other.env]\nA = "1"\n', encoding="utf-8")
    else:
        path.write_text(json.dumps({"theme": "kept", "mcpServers": {"other": {"command": "other", "env": {"A": "1"}}}}), encoding="utf-8")
    install(capsys, "--client", client, "--demo")
    install(capsys, "--client", client, "--demo")
    servers = entry(home, client)
    assert servers["other"] == {"command": "other", "env": {"A": "1"}}
    assert servers["pseudogate"]["args"] == ["--python", "3.12", "pseudogate", "--demo"]
    text = path.read_text(encoding="utf-8")
    assert ("model = \"kept\"" in text and "# my notes" in text) if client == "codex" else json.loads(text)["theme"] == "kept"


def test_a_codex_layout_the_editor_cannot_handle_is_refused_and_left_untouched(home, capsys):
    layout = '[mcp_servers]\npseudogate = { command = "mine" }\n'
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(layout, encoding="utf-8")
    code, _, _ = install(capsys, "--client", "codex", "--demo")
    assert code == 2
    assert path.read_text(encoding="utf-8") == layout


def test_a_codex_array_table_after_the_server_is_kept(home, capsys):
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.pseudogate]\ncommand = "old"\n[[hooks]]\nname = "kept"\n[mcp_servers.pseudogate-duckdb]\ncommand = "sibling"\n',
        encoding="utf-8",
    )
    install(capsys, "--client", "codex", "--demo")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"] == [{"name": "kept"}]
    assert data["mcp_servers"]["pseudogate-duckdb"]["command"] == "sibling"
    assert data["mcp_servers"]["pseudogate"]["args"] == ["--python", "3.12", "pseudogate", "--demo"]


def test_a_dotted_key_for_this_server_is_replaced_and_a_sibling_name_is_kept(home, capsys):
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        'mcp_servers.pseudogate = { command = "mine" }\nmcp_servers.pseudogate-duckdb.command = "sibling"\n',
        encoding="utf-8",
    )
    code, _, _ = install(capsys, "--client", "codex", "--demo")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert code == 0
    assert data["mcp_servers"]["pseudogate-duckdb"]["command"] == "sibling"
    assert data["mcp_servers"]["pseudogate"]["args"] == ["--python", "3.12", "pseudogate", "--demo"]


def test_adding_a_config_file_on_a_rerun_keeps_the_password_and_says_nothing_was_replaced(home, capsys):
    install(capsys, "--client", "gemini", "--postgres", CLOSED_PORT)
    path = home / ".gemini" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["pseudogate-postgres"]["env"]["PGPASSWORD"] = PASSWORD
    path.write_text(json.dumps(data), encoding="utf-8")
    (Path.cwd() / "pseudogate.yaml").write_text("personal: {}\n", encoding="utf-8")
    _, out, _ = install(capsys, "--client", "gemini", "--postgres", CLOSED_PORT, "--config", "pseudogate.yaml")
    saved = server(home, "gemini", "pseudogate-postgres")
    assert saved["env"]["PGPASSWORD"] == PASSWORD
    assert "--config" in saved["args"]
    assert "replaced" not in out


MYSQL_CLOSED_PORT = "mysql://reader@127.0.0.1:1/shop"


def test_a_mysql_entry_starts_python_312_with_the_mysql_extra(home, capsys):
    code, out, _ = install(capsys, "--client", "claude-code", "--mysql", MYSQL_CLOSED_PORT)
    saved = server(home, "claude-code", "pseudogate-mysql")
    assert saved["args"] == ["--python", "3.12", "--from", "pseudogate[mysql]", "pseudogate", "--mysql", MYSQL_CLOSED_PORT]
    assert "cannot reach MySQL at 127.0.0.1:1" in out
    assert "MYSQL_PWD" not in out
    assert code == 1


def test_a_password_in_the_mysql_url_is_refused_and_not_printed(home, capsys, caplog):
    code, out, err = install(capsys, "--client", "codex", "--mysql", f"mysql://reader:{PASSWORD}@127.0.0.1:1/shop")
    logged = err + caplog.text
    assert code == 2
    assert not (home / ".codex" / "config.toml").exists()
    assert PASSWORD not in out + logged
    assert "the MySQL address contains a password; leave it out of this command and add MYSQL_PWD" in logged


def test_the_mysql_password_step_when_check_runs_without_the_shells_mysql_pwd(home, capsys, monkeypatch, mysql_server):
    """The reader has a password, and the shell's MYSQL_PWD holds it: check runs without it, as the new
    entry would, so MySQL asks for one and the step says to add MYSQL_PWD to the entry."""
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    monkeypatch.setenv("MYSQL_PWD", args["password"])
    url = f"mysql://{MYSQL_READER}@{args['host']}:{args['port']}/{args['database']}"
    code, out, err = install(capsys, "--client", "gemini", "--mysql", url)
    step = [line for line in out.splitlines() if line.startswith("next:")][0]
    assert step.startswith(
        "next: Add MYSQL_PWD to the env of the pseudogate-mysql server in the Gemini CLI user settings (~/.gemini/settings.json)"
    )
    assert f"asks user {MYSQL_READER} for a password and none is set" in out
    assert args["password"] not in out + err + (home / ".gemini" / "settings.json").read_text(encoding="utf-8")
    assert os.environ["MYSQL_PWD"] == args["password"]
    assert code == 1


@pytest.mark.parametrize("client", ["claude-code", "codex", "gemini"])
def test_json_install_sqlite_verifies_user_entry_without_values(home, capsys, client):
    import sqlite3
    from contextlib import closing

    database = home / "synthetic.sqlite"
    with closing(sqlite3.connect(database)) as con:
        con.execute("CREATE TABLE shop(id INTEGER PRIMARY KEY, email TEXT)")
    code, out, err = install(capsys, "--json", "--client", client, "--sqlite", str(database))
    result = json.loads(out)
    assert code == 0 and result["installed"] and result["ok"]
    assert result["client"] == client and result["server"] == "pseudogate-sqlite"
    assert "new session" in result["next"]
    saved = server(home, client, result["server"])
    assert saved["args"][-2:] == ["--sqlite", str(database)]
    assert saved["env"]["PSEUDOGATE_TOKEN_KEY"] not in out + err
    assert str(database) not in out


def test_json_install_omits_invalid_arguments_and_passwords(home, capsys):
    for args in (["--unknown=" + PASSWORD], ["--postgres", f"postgresql://u:{PASSWORD}@localhost/shop"]):
        code, out, err = install(capsys, "--json", "--client", "codex", *args)
        assert code == 2 and json.loads(out)["error"]["code"] == "install"
        assert PASSWORD not in out + err
    assert not (home / CLIENT_FILES["codex"]).exists()
