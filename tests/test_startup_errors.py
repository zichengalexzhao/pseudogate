"""A server that cannot open its database says why and what to do in one line.

Intent: the agent-ready plan asks that startup failures print one line with the cause and
the fix, with no traceback, for Postgres unreachable or refusing, a missing DuckDB file,
no BigQuery credentials and a missing extra (naming the uvx form as well as pip), so an
agent reading the client's log can tell the user what to change. Each case runs the real
command in a child process, as an MCP client starts it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import READER_ROLE, TEST_KEY

KEPT_VARIABLES = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")


@pytest.fixture
def scratch_env(tmp_path) -> dict[str, str]:
    """No database settings or Google sign-in, in an empty home folder."""
    home = tmp_path / "home"
    home.mkdir()
    env = {name: os.environ[name] for name in KEPT_VARIABLES if name in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home),
        CLOUDSDK_CONFIG=str(home / "gcloud"),
        NO_GCE_CHECK="true",  # google.auth otherwise probes the cloud metadata server for about ten seconds
        PSEUDOGATE_TOKEN_KEY=TEST_KEY,
    )
    return env


def start(env: dict[str, str], *args: str, cwd: Path, blocked: tuple[str, ...] = ()) -> tuple[int, list[str]]:
    """Start the server as a client would, with ``blocked`` modules made unimportable; return its exit code and stderr lines."""
    prelude = "".join(f"sys.modules[{name!r}] = None; " for name in blocked)
    finished = subprocess.run(
        [sys.executable, "-c", f"import sys; {prelude}from pseudogate.cli import main; main({list(args)!r})"],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return finished.returncode, finished.stderr.splitlines()


def one_line(code: int, lines: list[str]) -> str:
    assert code == 2, lines
    assert len(lines) == 1, lines
    assert lines[0].startswith("pseudogate: ")
    return lines[0].removeprefix("pseudogate: ")


def test_postgres_refusing_the_connection(scratch_env, tmp_path):
    line = one_line(*start(scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", cwd=tmp_path))
    assert line == (
        "cannot reach Postgres at 127.0.0.1:1 (connection refused); start the database server, "
        "or fix the host and port in --postgres"
    )


def test_postgres_refusing_the_password(scratch_env, tmp_path, postgres_demo):
    from psycopg.conninfo import make_conninfo

    wrong = make_conninfo(postgres_demo, password="wrong-password-7731")
    code, lines = start(scratch_env, "--postgres", wrong, cwd=tmp_path)
    line = one_line(code, lines)
    assert line.startswith("Postgres at ")
    assert line.endswith(
        f"refused the password for role {READER_ROLE}; set the right password in PGPASSWORD in this server's "
        "settings in the MCP client, marked secret, never in chat or a project file"
    )
    assert "wrong-password-7731" not in line


def test_a_missing_duckdb_file(scratch_env, tmp_path):
    line = one_line(*start({**scratch_env, "PSEUDOGATE_SOURCE": "duckdb:data/shop.duckdb"}, cwd=tmp_path))
    assert line == (
        f"the DuckDB file {tmp_path / 'data' / 'shop.duckdb'} does not exist (a relative path is read from the "
        "folder pseudogate starts in); give the full path of an existing file in PSEUDOGATE_SOURCE"
    )


def test_bigquery_with_no_credentials(scratch_env, tmp_path):
    line = one_line(*start(scratch_env, "--bigquery", "example-project", cwd=tmp_path))
    assert line == (
        "no Google credentials for BigQuery; set GOOGLE_APPLICATION_CREDENTIALS in this server's settings to a "
        "service account key file outside the agent's folder, or run gcloud auth application-default login"
    )


def test_a_missing_postgres_extra_names_the_uvx_and_pip_installs(scratch_env, tmp_path):
    code, lines = start(
        scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", cwd=tmp_path, blocked=("psycopg", "presidio_analyzer")
    )
    assert one_line(code, lines) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --from 'pseudogate[postgres]' "
        "pseudogate, or pip install 'pseudogate[postgres]'"
    )


def test_a_missing_postgres_extra_keeps_presidio_in_the_install(scratch_env, tmp_path):
    # With presidio installed the server checks values by default; a fix naming postgres alone
    # would drop that without a word.
    from pseudogate.extras import NLP_MODEL_URL

    code, lines = start(scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", cwd=tmp_path, blocked=("psycopg",))
    assert one_line(code, lines) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --from "
        f"'pseudogate[postgres,presidio]' --with 'en-core-web-lg @ {NLP_MODEL_URL}' pseudogate, or pip install "
        "'pseudogate[postgres,presidio]' and python -m spacy download en_core_web_lg"
    )


def test_a_missing_postgres_extra_in_phi_mode_names_only_postgres(scratch_env, tmp_path):
    # PHI mode never loads presidio, so the fix leaves out presidio and its model even with
    # presidio installed and free-text cleaning asked for.
    code, lines = start(
        scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", "--phi", "--clean-free-text",
        cwd=tmp_path, blocked=("psycopg",),
    )
    assert one_line(code, lines) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --from 'pseudogate[postgres]' "
        "pseudogate, or pip install 'pseudogate[postgres]'"
    )
