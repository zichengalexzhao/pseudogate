"""pseudogate install writes a user-level client entry and prints one next step.

Intent: the approved install-command part. The command writes a Claude Code, Codex or
Gemini CLI user entry for the demo, a DuckDB file or Postgres, with absolute paths,
passes --python 3.12 when the postgres extra is needed, generates a token key that is
not printed, runs check, and prints the one next step for that client, including that
a new session is required. A database password is not written into the client file or
the shell. The new-session sentence is also in For AI agents and llms.txt.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import duckdb
import pytest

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


def test_postgres_passes_python_312_and_the_demo_does_not(home, capsys):
    code, out, _ = install(capsys, "--client", "gemini", "--postgres", "postgresql://reader@127.0.0.1:1/shop?connect_timeout=2")
    saved = server(home, "gemini", "pseudogate-postgres")
    assert saved["args"][:4] == ["--python", "3.12", "--from", "pseudogate[postgres]"]
    assert code == 1
    assert NEW_SESSION in out
    code, _, _ = install(capsys, "--client", "gemini", "--demo")
    demo = server(home, "gemini", "pseudogate")
    assert demo["args"] == ["pseudogate", "--demo"]
    assert code == 0


def test_the_token_key_is_written_and_absent_from_the_transcript(home, capsys):
    code, out, err = install(capsys, "--client", "codex", "--demo")
    saved = server(home, "codex", "pseudogate")
    key = saved["env"]["PSEUDOGATE_TOKEN_KEY"]
    assert len(key) == 64
    assert key not in out
    assert key not in err
    assert "PSEUDOGATE_TOKEN_KEY is set" in out
    assert code == 0
    again, out2, err2 = install(capsys, "--client", "codex", "--demo")
    assert server(home, "codex", "pseudogate")["env"]["PSEUDOGATE_TOKEN_KEY"] == key
    assert key not in out2 + err2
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


def test_a_password_in_the_environment_is_not_copied_into_the_client_file(home, monkeypatch, capsys):
    monkeypatch.setenv("PGPASSWORD", PASSWORD)
    code, out, err = install(capsys, "--client", "claude-code", "--postgres", "postgresql://reader@127.0.0.1:1/shop?connect_timeout=2")
    text = (home / ".claude.json").read_text(encoding="utf-8")
    assert "PGPASSWORD" not in text
    assert PASSWORD not in text
    assert PASSWORD not in out + err
    assert code == 1
    assert "Add PGPASSWORD to the pseudogate-postgres entry in Claude Code user settings" in out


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
    assert saved["args"] == ["pseudogate", "--demo"]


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
    assert data["mcp_servers"]["pseudogate"]["args"] == ["pseudogate", "--demo"]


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
