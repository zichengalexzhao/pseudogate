"""`pseudogate check` warns when the token key is not kept apart from the agent.

Intent: the approved key check warns when a key file or a client settings file is in
the agent's folder that sets the key (a client settings file or a .env file), and names
the Postgres parameter-log limit and the BigQuery job-metadata limit. It warns only: it
does not move the key or change logging, and the warning has no key value. Its check: a
planted key in a file in the agent folder produces a warning, and no warning when the file
sets no key or is outside the folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import TEST_KEY

from pseudogate.cli import main

PLANTED = "planted/key+value=9f3a"  # a base64 key can hold a slash
POSTGRES_LIMIT = "log_parameter_max_length = 0"
BIGQUERY_LIMIT = "job's metadata"
KEPT_VARIABLES = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")  # what Python and the databases need to run


@pytest.fixture
def agent_folder(tmp_path, monkeypatch) -> Path:
    """An empty project folder and a home of its own, with no database credentials in the environment."""
    for name in list(os.environ):
        if name not in KEPT_VARIABLES:
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    return folder


def check(capsys, *args: str) -> tuple[int, str]:
    with pytest.raises(SystemExit) as finished:
        main(["check", *args])
    return finished.value.code, capsys.readouterr().out


def test_a_planted_key_in_a_client_settings_file_in_the_agent_folder_warns_and_is_not_moved(agent_folder, capsys):
    settings = agent_folder / ".mcp.json"
    settings.write_text(
        json.dumps({"mcpServers": {"pseudogate": {"env": {"PSEUDOGATE_TOKEN_KEY": PLANTED}}}}),
        encoding="utf-8",
    )
    before = settings.read_bytes()

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "warn    key: the client settings file .mcp.json: " in out
    assert "sets PSEUDOGATE_TOKEN_KEY" in out
    assert "in the agent's folder" in out
    assert "user-level or secret settings" in out
    assert "does not move it" in out
    assert PLANTED not in out
    assert settings.read_bytes() == before


@pytest.mark.parametrize("entry", [
    {"command": "uvx", "args": ["pseudogate", "--demo"]},
    {"env": {"PSEUDOGATE_TOKEN_KEY": ""}},
    {"env": {"PSEUDOGATE_TOKEN_KEY": "${PSEUDOGATE_TOKEN_KEY}"}},
    {"env": {"PSEUDOGATE_TOKEN_KEY": "${env:PSEUDOGATE_TOKEN_KEY}"}},
    {"env": {"PSEUDOGATE_TOKEN_KEY": "${input:pseudogate-key}"}},
])
def test_a_settings_file_that_holds_no_key_does_not_warn(agent_folder, capsys, entry):
    (agent_folder / ".mcp.json").write_text(json.dumps({"mcpServers": {"pseudogate": entry}}), encoding="utf-8")

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "client settings file" not in out


def test_a_key_set_in_an_env_file_in_the_agent_folder_warns_without_the_value(agent_folder, capsys):
    env_file = agent_folder / ".env"
    env_file.write_text(f"APP_NAME=shop\nPSEUDOGATE_TOKEN_KEY={PLANTED}\n", encoding="utf-8")
    before = env_file.read_bytes()

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "warn    key: the file .env: " in out
    assert "in the agent's folder" in out
    assert PLANTED not in out
    assert env_file.read_bytes() == before


@pytest.mark.parametrize("default", [":-", "-"])
def test_a_default_value_in_a_variable_reference_is_a_key_in_the_file(agent_folder, capsys, default):
    value = "${PSEUDOGATE_TOKEN_KEY" + default + "plantedkey9f3a}"  # no punctuation, so a name pattern could match it
    (agent_folder / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"pseudogate": {"env": {"PSEUDOGATE_TOKEN_KEY": value}}}}),
        encoding="utf-8",
    )

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "warn    key: the client settings file .mcp.json: " in out
    assert "plantedkey9f3a" not in out


def test_in_the_home_folder_the_advice_does_not_say_to_move_the_key_into_user_settings(agent_folder, monkeypatch, capsys):
    home = Path(os.environ["HOME"])
    (home / ".gemini").mkdir()
    (home / ".gemini" / "settings.json").write_text(
        json.dumps({"mcpServers": {"pseudogate": {"env": {"PSEUDOGATE_TOKEN_KEY": PLANTED}}}}), encoding="utf-8"
    )
    monkeypatch.chdir(home)

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "the client settings file" in out
    assert "start the agent in a project folder" in out
    assert "user-level" not in out
    assert PLANTED not in out


def test_an_env_file_that_only_references_the_key_does_not_warn(agent_folder, capsys):
    (agent_folder / ".env").write_text("PSEUDOGATE_TOKEN_KEY=${PSEUDOGATE_TOKEN_KEY}\n", encoding="utf-8")

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "key: the file" not in out


def test_postgres_and_bigquery_name_the_pad_limits_and_the_demo_does_not(agent_folder, capsys):
    code, demo = check(capsys, "--demo")
    assert code == 0
    assert POSTGRES_LIMIT not in demo
    assert BIGQUERY_LIMIT not in demo

    code, postgres = check(capsys, "--postgres", "host=127.0.0.1 port=1 connect_timeout=1 dbname=shop user=reader")
    assert "warn    logging: " in postgres
    assert POSTGRES_LIMIT in postgres
    assert "does not change logging" in postgres
    assert BIGQUERY_LIMIT not in postgres

    _code, bigquery = check(capsys, "--bigquery", "made-up-project")
    assert "warn    logging: " in bigquery
    assert BIGQUERY_LIMIT in bigquery
    assert "does not change that" in bigquery
    assert POSTGRES_LIMIT not in bigquery


def test_known_limits_still_name_the_pad_limits_and_the_key_place():
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Known limits", 1)[1].split("## Development", 1)[0]
    assert POSTGRES_LIMIT in section
    assert BIGQUERY_LIMIT in section
    assert ".env" in section
    assert "does not change logging" in section
