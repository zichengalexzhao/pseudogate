"""`pseudogate check` warns when the token key is not kept apart from the agent.

Intent: the approved key check warns when a key file or a client settings file is in
the agent's folder, and names the Postgres parameter-log limit and the BigQuery
job-metadata limit. It warns only: it does not move the key or change logging, and
the warning has no key value. Its check: a planted key path in the agent folder
produces a warning, and that warning is absent when the path is outside the folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import TEST_KEY

from pseudogate.cli import main

PLANTED = "planted-key-value-9f3a"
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


def test_a_planted_key_path_in_the_agent_folder_warns_and_is_not_moved(agent_folder, monkeypatch, capsys):
    key_file = agent_folder / "secrets" / "token.key"
    key_file.parent.mkdir()
    key_file.write_text(PLANTED, encoding="utf-8")
    before = key_file.read_bytes()
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY_FILE", "secrets/token.key")

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "warn    key: the key file secrets/token.key: " in out
    assert "in the agent's folder" in out
    assert "does not move it" in out
    assert PLANTED not in out
    assert key_file.read_bytes() == before
    assert key_file.is_file()


def test_a_key_value_in_the_file_variable_is_not_printed(agent_folder, monkeypatch, capsys):
    # A value with no path separator that names no file is not a path. Printing it would leak the key.
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY_FILE", PLANTED)

    code, out = check(capsys, "--demo")

    assert code == 0
    assert PLANTED not in out
    assert "the key file" not in out


def test_a_key_path_outside_the_agent_folder_does_not_warn(agent_folder, tmp_path, monkeypatch, capsys):
    outside = tmp_path / "vault" / "token.key"
    outside.parent.mkdir()
    outside.write_text(PLANTED, encoding="utf-8")
    before = outside.read_bytes()
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY_FILE", str(outside))

    code, out = check(capsys, "--demo")

    assert code == 0
    assert "the key file" not in out
    assert PLANTED not in out
    assert outside.read_bytes() == before


def test_a_client_settings_file_in_the_agent_folder_warns_without_the_value(agent_folder, capsys):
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
    assert PLANTED not in out
    assert settings.read_bytes() == before


def test_a_settings_file_that_does_not_set_the_key_does_not_warn(agent_folder, capsys):
    (agent_folder / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"pseudogate": {"command": "uvx", "args": ["pseudogate", "--demo"]}}}),
        encoding="utf-8",
    )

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
    assert PLANTED not in out
    assert env_file.read_bytes() == before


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


def test_known_limits_still_name_the_pad_limits_and_the_key_file():
    readme = Path("README.md").read_text(encoding="utf-8")
    section = readme.split("## Known limits", 1)[1].split("## Development", 1)[0]
    assert POSTGRES_LIMIT in section
    assert BIGQUERY_LIMIT in section
    assert "PSEUDOGATE_TOKEN_KEY_FILE" in section
    assert "does not change logging" in section
